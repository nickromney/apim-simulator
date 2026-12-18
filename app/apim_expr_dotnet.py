"""The .NET values a policy expression can hold that Python has no direct match for.

DateTime, TimeSpan, StringBuilder, regular-expression matches, key/value pairs
and Newtonsoft JSON text. Each behaves as a live gateway's did on 2026-12-11.
Nothing here reads a request.
"""

from __future__ import annotations

import datetime
import json
import math
import re
import uuid
from collections.abc import Iterable, Iterator
from decimal import Decimal
from typing import Any

from app.apim_expr_format import JSON_DATE_PATTERN, format_datetime, format_timespan

EXPRESSION_FAILED = "Expression evaluation failed."
NULL_REFERENCE = "Object reference not set to an instance of an object."


# The characters .NET's char.IsWhiteSpace accepts, which string.Trim() removes.
DOTNET_WHITESPACE = (
    "\t\n\v\f\r \x85\xa0\u1680" + "".join(map(chr, range(0x2000, 0x200B))) + "\u2028\u2029\u202f\u205f\u3000"
)


class DotNetError(ValueError):
    """An exception .NET would raise, with the message a live gateway puts in LastError."""

    def __init__(self, message: str):
        super().__init__(f"{EXPRESSION_FAILED} {message}")


class TimeSpan(datetime.timedelta):
    """System.TimeSpan."""

    @classmethod
    def of(cls, value: datetime.timedelta) -> TimeSpan:
        return cls(days=value.days, seconds=value.seconds, microseconds=value.microseconds)

    @property
    def TotalMilliseconds(self) -> float:
        return self / datetime.timedelta(milliseconds=1)

    @property
    def TotalSeconds(self) -> float:
        return self.total_seconds()

    @property
    def TotalMinutes(self) -> float:
        return self.total_seconds() / 60

    @property
    def TotalHours(self) -> float:
        return self.total_seconds() / 3600

    @property
    def TotalDays(self) -> float:
        return self.total_seconds() / 86_400

    @property
    def Days(self) -> int:
        return self.days

    @property
    def Hours(self) -> int:
        return self.seconds // 3600

    @property
    def Minutes(self) -> int:
        return self.seconds // 60 % 60

    @property
    def Seconds(self) -> int:
        return self.seconds % 60

    @property
    def Milliseconds(self) -> int:
        return self.microseconds // 1000

    @property
    def Ticks(self) -> int:
        return (self.days * 86_400 + self.seconds) * 10_000_000 + self.microseconds * 10

    def __str__(self) -> str:
        return format_timespan(self)


class _TimeSpanNamespace:
    Zero = TimeSpan(0)

    @staticmethod
    def FromMilliseconds(value: float) -> TimeSpan:
        return TimeSpan(milliseconds=value)

    @staticmethod
    def FromSeconds(value: float) -> TimeSpan:
        return TimeSpan(seconds=value)

    @staticmethod
    def FromMinutes(value: float) -> TimeSpan:
        return TimeSpan(minutes=value)

    @staticmethod
    def FromHours(value: float) -> TimeSpan:
        return TimeSpan(hours=value)

    @staticmethod
    def FromDays(value: float) -> TimeSpan:
        return TimeSpan(days=value)


TIMESPAN_NAMESPACE = _TimeSpanNamespace()


class DateTime(datetime.datetime):
    """System.DateTime. A naive value is DateTimeKind.Unspecified, datetime.UTC is Utc, any other offset Local."""

    @classmethod
    def of(cls, value: datetime.datetime) -> DateTime:
        return cls(
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.microsecond,
            tzinfo=value.tzinfo,
        )

    @property
    def Value(self) -> DateTime:
        """Nullable<DateTime>.Value."""
        return self

    def _shift(self, delta: datetime.timedelta) -> DateTime:
        return DateTime.of(self + delta)

    def AddDays(self, value: float) -> DateTime:
        return self._shift(datetime.timedelta(days=value))

    def AddHours(self, value: float) -> DateTime:
        return self._shift(datetime.timedelta(hours=value))

    def AddMinutes(self, value: float) -> DateTime:
        return self._shift(datetime.timedelta(minutes=value))

    def AddSeconds(self, value: float) -> DateTime:
        return self._shift(datetime.timedelta(seconds=value))

    def AddMilliseconds(self, value: float) -> DateTime:
        return self._shift(datetime.timedelta(milliseconds=value))

    def Add(self, value: datetime.timedelta) -> DateTime:
        return self._shift(value)

    def Subtract(self, value: Any) -> Any:
        return self - value

    def AddMonths(self, value: int) -> DateTime:
        month = self.month - 1 + int(value)
        year, month = self.year + month // 12, month % 12 + 1
        day = min(self.day, _days_in_month(year, month))
        return DateTime.of(self.replace(year=year, month=month, day=day))

    def AddYears(self, value: int) -> DateTime:
        return self.AddMonths(int(value) * 12)

    def ToUniversalTime(self) -> DateTime:
        return DateTime.of(self.astimezone(datetime.UTC))

    def ToLocalTime(self) -> DateTime:
        return DateTime.of(self.astimezone())

    def __sub__(self, other: Any) -> Any:
        # DateTime minus DateTime is a TimeSpan in .NET; minus a TimeSpan, a DateTime.
        if isinstance(other, datetime.datetime):
            return TimeSpan.of(datetime.datetime.__sub__(self, other))
        return DateTime.of(datetime.datetime.__add__(self, -other))

    @property
    def Year(self) -> int:
        return self.year

    @property
    def Month(self) -> int:
        return self.month

    @property
    def Day(self) -> int:
        return self.day

    @property
    def Hour(self) -> int:
        return self.hour

    @property
    def Minute(self) -> int:
        return self.minute

    @property
    def Second(self) -> int:
        return self.second

    @property
    def Millisecond(self) -> int:
        return self.microsecond // 1000

    @property
    def DayOfYear(self) -> int:
        return self.timetuple().tm_yday

    @property
    def DayOfWeek(self) -> str:
        return format_datetime(self, "dddd")

    @property
    def Date(self) -> DateTime:
        return DateTime.of(self.replace(hour=0, minute=0, second=0, microsecond=0))

    @property
    def Ticks(self) -> int:
        """A long: 100-nanosecond intervals since 0001-01-01 in this value's own clock."""
        from app.apim_expr_runtime import Long

        delta = self.replace(tzinfo=None) - datetime.datetime(1, 1, 1)
        return Long((delta.days * 86_400 + delta.seconds) * 10_000_000 + delta.microseconds * 10)

    def __str__(self) -> str:
        return format_datetime(self)


def _days_in_month(year: int, month: int) -> int:
    following = datetime.date(year + month // 12, month % 12 + 1, 1)
    return (following - datetime.timedelta(days=1)).day


class DateTimeKind:
    Unspecified = "Unspecified"
    Utc = "Utc"
    Local = "Local"


def new_datetime(year: int, month: int, day: int, *rest: Any) -> DateTime:
    """new DateTime(y, M, d[, h, m, s[, ms]][, kind])."""
    kind = rest[-1] if rest and isinstance(rest[-1], str) else DateTimeKind.Unspecified
    parts = [int(part) for part in rest if not isinstance(part, str)]
    hour, minute, second, millisecond = [*parts, 0, 0, 0, 0][:4]
    value = datetime.datetime(year, month, day, hour, minute, second, millisecond * 1000)
    if kind == DateTimeKind.Utc:
        value = value.replace(tzinfo=datetime.UTC)
    elif kind == DateTimeKind.Local:
        value = value.astimezone()
    return DateTime.of(value)


def parse_datetime(text: str) -> DateTime:
    """DateTime.Parse / Convert.ToDateTime for ISO 8601 text; a trailing Z or offset gives local time, as .NET does."""
    value = datetime.datetime.fromisoformat(str(text).strip())
    if value.tzinfo is not None:
        value = value.astimezone()
    return DateTime.of(value)


class StringBuilder:
    """System.Text.StringBuilder."""

    def __init__(self, value: Any = ""):
        self._parts: list[str] = [] if value in ("", None) or isinstance(value, int) else [str(value)]

    def Append(self, value: Any) -> StringBuilder:
        from app.apim_expr_runtime import _csharp_tostring

        if value is not None:
            self._parts.append(_csharp_tostring(value))
        return self

    def AppendLine(self, value: Any = "") -> StringBuilder:
        return self.Append(value).Append("\r\n")

    def Clear(self) -> StringBuilder:
        self._parts.clear()
        return self

    @property
    def Length(self) -> int:
        return len(str(self))

    def __str__(self) -> str:
        return "".join(self._parts)


class KeyValuePair:
    """A dictionary entry as LINQ and foreach see it; a JObject entry also answers to Name."""

    __slots__ = ("Key", "Value")

    def __init__(self, key: Any, value: Any):
        self.Key = key
        self.Value = value

    @property
    def Name(self) -> Any:
        return self.Key

    def __str__(self) -> str:
        return f"[{self.Key}, {self.Value}]"


def enumerate_items(value: Any) -> Iterable[Any]:
    """What `foreach` and LINQ walk: a dictionary yields its entries, a string its characters."""
    if value is None:
        raise ValueError(NULL_REFERENCE)
    if isinstance(value, dict):
        return [KeyValuePair(key, item) for key, item in value.items()]
    if isinstance(value, (bytes, bytearray)):
        return list(value)
    return value


class RegexGroup:
    def __init__(self, match: re.Match[str] | None, group: int | str):
        found = None
        if match is not None:
            try:
                found = match.group(group)
            except IndexError:
                found = None
        self.Success = found is not None
        self.Value = found or ""
        self.Index = match.start(group) if found is not None and match is not None else 0
        self.Length = len(self.Value)

    def __str__(self) -> str:
        return self.Value


class RegexGroups:
    def __init__(self, match: re.Match[str] | None):
        self._match = match

    def __getitem__(self, key: int | str) -> RegexGroup:
        return RegexGroup(self._match, key)

    @property
    def Count(self) -> int:
        return (len(self._match.groups()) + 1) if self._match is not None else 1


class RegexMatch(RegexGroup):
    """System.Text.RegularExpressions.Match; an empty match has Success false and an empty Value."""

    def __init__(self, match: re.Match[str] | None):
        super().__init__(match, 0)
        self.Groups = RegexGroups(match)


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime.datetime):
        return format_datetime(value, JSON_DATE_PATTERN)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime.timedelta):
        return format_timespan(value)
    if isinstance(value, StringBuilder):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _json_ready(value: Any) -> Any:
    """Floats Python cannot write as JSON (NaN, infinity) become what Newtonsoft writes."""
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def json_text(value: Any, *, indented: bool) -> str:
    """Newtonsoft's ToString(): indented with CRLF line ends, or compact for Formatting.None."""
    ready = _json_ready(value)
    if indented:
        return json.dumps(ready, ensure_ascii=False, indent=2, default=_json_default).replace("\n", "\r\n")
    return json.dumps(ready, ensure_ascii=False, separators=(",", ":"), default=_json_default)


def walk_path(value: Any, path: str) -> Any:
    """JToken.SelectToken for dotted names and [index] steps; a missing step is null."""
    for name, index in re.findall(r"([^.\[\]]+)|\[(\d+)\]", path):
        if value is None:
            return None
        if index:
            position = int(index)
            value = value[position] if isinstance(value, list) and position < len(value) else None
        else:
            value = value.get(name) if isinstance(value, dict) else None
    return value


def iterate(values: Any) -> Iterator[Any]:
    return iter(enumerate_items(values))
