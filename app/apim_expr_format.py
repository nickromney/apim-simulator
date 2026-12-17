""".NET text formatting for policy expressions: numbers, dates, times and `string.Format`.

A live gateway runs expressions under an invariant, en-US-shaped culture. The
outputs below were each observed on a Developer-tier service on 2026-12-11:
`DateTime.ToString()` is `12/11/2026 6:52:33 PM`, `"o"` has seven fractional
digits and `Z` for UTC, `(1.0/3).ToString()` is `0.3333333333333333`, `1e21`
prints as `1E+21`, `1234567.891.ToString("N2")` is `1,234,567.89` and
`1234.5.ToString("C")` is `$1,234.50`.

Nothing here reads a request.
"""

from __future__ import annotations

import datetime
import math
import re
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# en-US standard date and time patterns.
_STANDARD_DATE_PATTERNS = {
    "d": "M/d/yyyy",
    "D": "dddd, MMMM d, yyyy",
    "f": "dddd, MMMM d, yyyy h:mm tt",
    "F": "dddd, MMMM d, yyyy h:mm:ss tt",
    "g": "M/d/yyyy h:mm tt",
    "G": "M/d/yyyy h:mm:ss tt",
    "m": "MMMM d",
    "M": "MMMM d",
    "o": "yyyy'-'MM'-'dd'T'HH':'mm':'ss'.'fffffffK",
    "O": "yyyy'-'MM'-'dd'T'HH':'mm':'ss'.'fffffffK",
    "r": "ddd, dd MMM yyyy HH':'mm':'ss 'GMT'",
    "R": "ddd, dd MMM yyyy HH':'mm':'ss 'GMT'",
    "s": "yyyy'-'MM'-'dd'T'HH':'mm':'ss",
    "t": "h:mm tt",
    "T": "h:mm:ss tt",
    "u": "yyyy'-'MM'-'dd HH':'mm':'ss'Z'",
    "y": "MMMM yyyy",
    "Y": "MMMM yyyy",
}
# Newtonsoft writes a DateTime into JSON as ISO 8601 without trailing zero fractions.
JSON_DATE_PATTERN = "yyyy'-'MM'-'dd'T'HH':'mm':'ss.FFFFFFFK"

_DATE_TOKEN = re.compile(r"'[^']*'|\"[^\"]*\"|\\.|%|([yMdHhmsfFtKz])\1*|.", re.DOTALL)


def date_kind(value: datetime.datetime) -> str:
    """DateTimeKind as this module models it: naive is Unspecified, UTC is Utc, any other offset is Local."""
    if value.tzinfo is None:
        return "Unspecified"
    return "Utc" if value.tzinfo is datetime.UTC else "Local"


def _offset(value: datetime.datetime, colon: bool = True) -> str:
    offset = value.utcoffset() or datetime.timedelta(0)
    minutes = int(offset.total_seconds()) // 60
    sign = "-" if minutes < 0 else "+"
    hours, minutes = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{minutes:02d}" if colon else f"{sign}{hours:02d}"


def _kind_suffix(value: datetime.datetime) -> str:
    kind = date_kind(value)
    return "Z" if kind == "Utc" else _offset(value) if kind == "Local" else ""


def _year(value: datetime.datetime, width: int) -> str:
    return (
        f"{value.year % 100:02d}" if width == 2 else f"{value.year % 100}" if width == 1 else f"{value.year:0{width}d}"
    )


def _month(value: datetime.datetime, width: int) -> str:
    if width >= 4:
        return _MONTHS[value.month - 1]
    return _MONTHS[value.month - 1][:3] if width == 3 else f"{value.month:0{width}d}"


def _day(value: datetime.datetime, width: int) -> str:
    if width >= 4:
        return _DAYS[value.weekday()]
    return _DAYS[value.weekday()][:3] if width == 3 else f"{value.day:0{width}d}"


def _fraction(value: datetime.datetime, width: int, trim: bool) -> str:
    digits = f"{value.microsecond * 10:07d}"[:width]
    return digits.rstrip("0") if trim else digits


def _hour12(value: datetime.datetime, width: int) -> str:
    return f"{(value.hour % 12) or 12:0{min(width, 2)}d}"


def _zone(value: datetime.datetime, width: int) -> str:
    if width >= 3:
        return _offset(value)
    return (
        _offset(value, colon=False) if width == 2 else _offset(value, colon=False).replace("+0", "+").replace("-0", "-")
    )


_DATE_PARTS: dict[str, Callable[[datetime.datetime, int], str]] = {
    "y": _year,
    "M": _month,
    "d": _day,
    "H": lambda value, width: f"{value.hour:0{min(width, 2)}d}",
    "h": _hour12,
    "m": lambda value, width: f"{value.minute:0{min(width, 2)}d}",
    "s": lambda value, width: f"{value.second:0{min(width, 2)}d}",
    "f": lambda value, width: _fraction(value, width, trim=False),
    "F": lambda value, width: _fraction(value, width, trim=True),
    "t": lambda value, width: ("AM" if value.hour < 12 else "PM")[:width],
    "K": lambda value, width: _kind_suffix(value),
    "z": _zone,
}


def _custom_date(value: datetime.datetime, pattern: str) -> str:
    out: list[str] = []
    for match in _DATE_TOKEN.finditer(pattern):
        token = match.group(0)
        part = _DATE_PARTS.get(token[0]) if match.group(1) else None
        if part is not None:
            text = part(value, len(token))
            if not text and token[0] == "F" and out and out[-1].endswith("."):
                # An all-zero F fraction drops its decimal point too.
                out[-1] = out[-1][:-1]
            out.append(text)
        elif token[0] in "'\"" and len(token) > 1:
            out.append(token[1:-1])
        elif token.startswith("\\"):
            out.append(token[1:])
        elif token != "%":
            out.append(token)
    return "".join(out)


def format_datetime(value: datetime.datetime, format_string: str | None = None) -> str:
    """DateTime.ToString(format) with en-US patterns; no format is "G"."""
    pattern = format_string or "G"
    if len(pattern) == 1:
        if pattern not in _STANDARD_DATE_PATTERNS:
            raise FormatError("Input string was not in a correct format.")
        if pattern in "rRu" and date_kind(value) == "Local":
            value = value.astimezone(datetime.UTC)
        pattern = _STANDARD_DATE_PATTERNS[pattern]
    return _custom_date(value, pattern)


def format_timespan(value: datetime.timedelta) -> str:
    """TimeSpan.ToString(): [-][d.]hh:mm:ss[.fffffff]."""
    ticks = (value.days * 86_400 + value.seconds) * 10_000_000 + value.microseconds * 10
    sign = "-" if ticks < 0 else ""
    ticks = abs(ticks)
    seconds, fraction = divmod(ticks, 10_000_000)
    minutes, second = divmod(seconds, 60)
    hours, minute = divmod(minutes, 60)
    days, hour = divmod(hours, 24)
    text = f"{sign}{f'{days}.' if days else ''}{hour:02d}:{minute:02d}:{second:02d}"
    return text + (f".{fraction:07d}" if fraction else "")


class FormatError(ValueError):
    """A format string .NET refuses."""


def format_double(value: float, most_digits: int = 15) -> str:
    """double.ToString(): the shortest text that round-trips, switching to E notation at 1E+15 and 1E-05.

    The "R" format, which the JSON writers use, keeps 17 digits before it switches (a live gateway, 2026-12-17).
    """
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "-∞" if value < 0 else "∞"
    if value == 0:
        return "-0" if math.copysign(1.0, value) < 0 else "0"
    sign = "-" if value < 0 else ""
    digits_tuple, exponent = Decimal(repr(abs(value))).normalize().as_tuple()[1:]
    digits = "".join(str(digit) for digit in digits_tuple)
    point = len(digits) + int(exponent)  # digits before the decimal point
    magnitude = point - 1
    if magnitude >= most_digits or magnitude < -4:
        mantissa = digits[0] + (f".{digits[1:]}" if len(digits) > 1 else "")
        return f"{sign}{mantissa}E{'-' if magnitude < 0 else '+'}{abs(magnitude):02d}"
    if point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
        return f"{sign}{digits}{'0' * (point - len(digits))}"
    return f"{sign}{digits[:point]}.{digits[point:]}"


def _fixed(value: float | int | Decimal, decimals: int, grouped: bool) -> str:
    if isinstance(value, Decimal):
        # .NET rounds a decimal half away from zero when it formats one.
        value = value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
        return f"{value:,.{decimals}f}" if grouped else f"{value:.{decimals}f}"
    return f"{value:,.{decimals}f}" if grouped else f"{value:.{decimals}f}"


def _exponential(value: float | int | Decimal, decimals: int, upper: bool) -> str:
    text = f"{float(value):.{decimals}e}"
    mantissa, _, exponent = text.partition("e")
    sign = "-" if exponent.startswith("-") else "+"
    letter = "E" if upper else "e"
    return f"{mantissa}{letter}{sign}{int(exponent.lstrip('+-')):03d}"


def _integer_only(value: Any, specifier: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise FormatError(f"Format specifier '{specifier}' is only valid for integral types.")
    return value


def _standard_number(value: Any, letter: str, precision: int | None) -> str:
    upper = letter.upper()
    if upper == "N":
        return _fixed(value, 2 if precision is None else precision, grouped=True)
    if upper == "F":
        return _fixed(value, 2 if precision is None else precision, grouped=False)
    if upper == "P":
        return _fixed(value * 100, 2 if precision is None else precision, grouped=True) + "%"
    if upper == "C":
        text = _fixed(abs(value), 2 if precision is None else precision, grouped=True)
        return f"-${text}" if value < 0 else f"${text}"
    if upper == "E":
        return _exponential(value, 6 if precision is None else precision, letter == "E")
    if upper == "D":
        number = _integer_only(value, letter)
        return ("-" if number < 0 else "") + f"{abs(number):0{precision or 1}d}"
    if upper == "X":
        number = _integer_only(value, letter) & ((1 << 64) - 1 if value < 0 else -1)
        text = f"{number:0{precision or 1}x}"
        return text.upper() if letter == "X" else text
    return format_number(value)


def _custom_number(value: Any, pattern: str) -> str:
    """The common custom numeric patterns: `0.00`, `#,##0.##`, `000`."""
    integral, _, fraction = pattern.partition(".")
    required = fraction.count("0")
    optional = fraction.count("#")
    text = _fixed(value, required + optional, grouped="," in integral)
    if optional:
        whole, _, digits = text.partition(".")
        digits = digits[: required + optional].rstrip("0").ljust(required, "0")
        text = f"{whole}.{digits}" if digits else whole
    width = integral.replace(",", "").count("0")
    negative = text.startswith("-")
    body = text.lstrip("-")
    whole, dot, rest = body.partition(".")
    if width and len(whole.replace(",", "")) < width:
        whole = whole.zfill(width)
    if not width and whole == "0" and integral.replace(",", "").strip("#") == "" and dot:
        whole = ""
    return ("-" if negative else "") + whole + dot + rest


_STANDARD_NUMBER = re.compile(r"([CcDdEeFfGgNnPpRrXx])(\d{0,2})")


def format_number(value: Any, format_string: str | None = None) -> str:
    """int/long/double/decimal.ToString(format) under the invariant culture."""
    if format_string:
        standard = _STANDARD_NUMBER.fullmatch(format_string)
        if standard is None:
            return _custom_number(value, format_string)
        letter, precision = standard.group(1), standard.group(2)
        if letter.upper() not in "GR":
            return _standard_number(value, letter, int(precision) if precision else None)
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return format_double(value)
    if isinstance(value, Decimal):
        return _decimal_text(value)
    return str(value)


def _decimal_text(value: Decimal) -> str:
    text = f"{value:f}"
    return "0" if text in {"-0", "0"} else text


_COMPOSITE_HOLE = re.compile(r"\{\{|\}\}|\{(\d+)(?:\s*,\s*(-?\d+))?(?::([^}]*))?\}|[{}]")


def composite_format(pattern: str, arguments: tuple[Any, ...], render: Callable[[Any, str | None], str]) -> str:
    """string.Format: {index[,alignment][:format]} holes, with {{ and }} for braces."""

    def fill(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in {"{{", "}}"}:
            return token[0]
        if match.group(1) is None:
            raise FormatError("Input string was not in a correct format.")
        index = int(match.group(1))
        if index >= len(arguments):
            raise FormatError(
                "Index (zero based) must be greater than or equal to zero and less than the size of the argument list."
            )
        argument = arguments[index]
        text = "" if argument is None else render(argument, match.group(3))
        alignment = int(match.group(2) or 0)
        return text.rjust(alignment) if alignment > 0 else text.ljust(-alignment)

    return _COMPOSITE_HOLE.sub(fill, pattern)
