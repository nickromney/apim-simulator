"""What each expression helper answers, written as the C# a policy author writes and the .NET result.

Every row states a result, not that two evaluations agree: a helper that always failed would pass that.

Accepted equivalents (mutmut keys under `app.apim_expr_runtime.`):

- `x__truncated_quotient__mutmut_7`, `_8`, `_10` and `_11` move the sign test to
  take in zero. A zero dividend has no sign to lose, and a zero divisor is refused first.
- `x__csharp_divide__mutmut_31` and `_40` divide infinity by one, or multiply it by two.
- `x__csharp_try_parse__mutmut_2` and `_4` read null as "None" or "XXXX", which is
  no more a number than `""` is.
- `x__bind_try_parse_jwt__mutmut_3` reads null as the token "None", which is not a JWT either.
- `x__csharp_compare_to__mutmut_10` treats a string and a non-string as two
  strings. Comparing them fails either way.
- `x__throw__mutmut_3` reads `Message` from a thrown null, which is the same
  NullReferenceException.
- `x__format_guid__mutmut_6`, `xǁ_EncodingASCIIǁGetBytes__mutmut_7` and
  `xǁ_EncodingASCIIǁGetString__mutmut_11` change the case of a name read in any case.
- `mutmut_6` of `EscapeDataString` and of `EscapeUriString`, and `mutmut_13` of
  `UrlEncode`, add X to the safe characters. A letter is always safe.
- `mutmut_1` of `_python_regex`, of `_RegexInstance.__init__` and of `IsMatch`,
  `Match`, `Replace` and `split` in `_RegexNamespace` default the options to 1, a
  bit that `re` gives no meaning.
- `xǁExpressionMapǁ__init____mutmut_5` and `_12` skip the quick copy of a plain
  dict. The loop after it builds the same map.
- `x_build_environment__mutmut_18` hands the bound helpers no context. None of
  today's reads it; test the context when one does.
- `mutmut_1`, `_2` and `_3` of `SerializeObject` rename its default formatting,
  which is only compared with "Formatting.Indented".
"""

from __future__ import annotations

import base64
import datetime
import json
import math
import uuid
from decimal import Decimal
from typing import Any

import jwt
import pytest
from node_ids import plain

from app import apim_expr_runtime as runtime
from app.apim_expr import build_expression_context, evaluate_apim_expression
from app.policy import PolicyRequest

DATA = {
    "text": "Hello",
    "none": None,
    "n": 7,
    "long": runtime.Long(5),
    "d": 2.5,
    "flag": True,
    "money": Decimal("1.50"),
    "guid": uuid.UUID("0f8fad5b-d9cb-469f-a165-70867728950e"),
    "bytes": b"\x01\xab",
}


def _evaluate(expression: str) -> Any:
    request = PolicyRequest(method="GET", path="/api", query={}, headers={}, variables={}, policy_variables=dict(DATA))
    return evaluate_apim_expression(f"@({expression})", build_expression_context(request))


def _answers(rows: list[tuple[str, Any]]) -> Any:
    return pytest.mark.parametrize(("expression", "expected"), rows, ids=[plain(row[0]) for row in rows])


def _check(expression: str, expected: Any) -> None:
    actual = _evaluate(expression)
    assert actual == expected
    # 1, 1.0 and True are equal in Python and different answers in C#.
    assert isinstance(actual, type(expected))
    assert isinstance(actual, bool) is isinstance(expected, bool)


def _refusal(expression: str) -> str:
    with pytest.raises(ValueError) as refused:
        _evaluate(expression)
    return str(refused.value).removeprefix("Expression evaluation failed. ")


NUMBERS = "new [] {3, 1, 2}"
EMPTY = "new int[] {}"


@_answers(
    [
        (f"({NUMBERS}).ToList()", [3, 1, 2]),
        (f"({NUMBERS}).Select(x => x * 2)", [6, 2, 4]),
        (f"({NUMBERS}).Where(x => x > 1)", [3, 2]),
        (f"({NUMBERS}).OrderBy(x => x)", [1, 2, 3]),
        (f"({NUMBERS}).OrderBy(x => 0 - x)", [3, 2, 1]),
        (f"({NUMBERS}).OrderByDescending(x => x)", [3, 2, 1]),
        (f"({NUMBERS}).OrderByDescending(x => 0 - x)", [1, 2, 3]),
        (f"({NUMBERS}).Aggregate((a, b) => a - b)", 0),
        (f"({NUMBERS}).Aggregate(10, (a, b) => a - b)", 4),
        (f"({EMPTY}).Aggregate(10, (a, b) => a - b)", 10),
        (f"({NUMBERS}).Sum()", 6),
        (f"({NUMBERS}).Sum(x => x * 2)", 12),
        (f"({NUMBERS}).Max()", 3),
        (f"({NUMBERS}).Max(x => 0 - x)", -1),
        (f"({NUMBERS}).Min()", 1),
        (f"({NUMBERS}).Min(x => 0 - x)", -3),
        (f"({NUMBERS}).Average()", 2.0),
        (f"({NUMBERS}).Average(x => x * 3)", 6.0),
        (f"({NUMBERS}).Count()", 3),
        (f"({NUMBERS}).Count(x => x > 1)", 2),
        (f"({NUMBERS}).First()", 3),
        (f"({NUMBERS}).First(x => x < 3)", 1),
        (f"({NUMBERS}).FirstOrDefault()", 3),
        (f"({NUMBERS}).FirstOrDefault(x => x < 3)", 1),
        (f"({NUMBERS}).LastOrDefault()", 2),
        (f"({NUMBERS}).LastOrDefault(x => x > 2)", 3),
        ("(new [] {2, 1, 2}).Distinct()", [2, 1]),
        (f"({NUMBERS}).Skip(1)", [1, 2]),
        (f"({NUMBERS}).Skip(0 - 1)", [3, 1, 2]),
        (f"({NUMBERS}).Take(2)", [3, 1]),
        (f"({NUMBERS}).Take(0 - 1)", []),
        (f"({NUMBERS}).Reverse()", [2, 1, 3]),
        (f"({NUMBERS}).Any()", True),
        (f"({EMPTY}).Any()", False),
        (f"({NUMBERS}).Any(x => x > 2)", True),
        (f"({NUMBERS}).Any(x => x > 3)", False),
        (f"({NUMBERS}).All(x => x > 0)", True),
        (f"({NUMBERS}).All(x => x > 1)", False),
        (f"({NUMBERS}).IndexOf(2)", 2),
        (f"({NUMBERS}).IndexOf(9)", -1),
        (f"({NUMBERS}).Length", 3),
        (f"({NUMBERS}).Contains(9)", False),
    ]
)
def test_a_sequence_operator_answers_as_linq_does(expression: str, expected: Any) -> None:
    _check(expression, expected)


@pytest.mark.parametrize("operator", ["FirstOrDefault()", "FirstOrDefault(x => x > 0)", "LastOrDefault()"])
def test_the_default_of_an_empty_sequence_is_null_here(operator: str) -> None:
    """C# gives 0 for an int[]; the simulator does not keep an element type."""
    assert _evaluate(f"({EMPTY}).{operator}") is None


@pytest.mark.parametrize("operator", ["First()", "Max()", "Min()", "Average()", "Aggregate((a, b) => a + b)"])
def test_an_operator_that_needs_an_element_refuses_an_empty_sequence(operator: str) -> None:
    assert _refusal(f"({EMPTY}).{operator}") == "Sequence contains no elements"


@_answers(
    [
        ('"Hello".Remove(2)', "He"),
        ('"Hello".Remove(1, 2)', "Hlo"),
        ('"Hello".Substring(1)', "ello"),
        ('"Hello".Substring(5)', ""),
        ('"Hello".Substring(0, 5)', "Hello"),
        ('"Hello".Substring(1, 0)', ""),
        ('"Hello".Substring(1, 3)', "ell"),
        ('"Hello".IndexOf("l")', 2),
        ('"Hello".IndexOf("H")', 0),
        ('"Hello".IndexOf("l", 3)', 3),
        ('"Hello".IndexOf("z")', -1),
        ('"Hello".CompareTo("hello")', 1),
        ('"hello".CompareTo("Hello")', -1),
        ('"a".CompareTo("B")', -1),
        ('"b".CompareTo("A")', 1),
        ('"a".CompareTo("a")', 0),
        ('"a".CompareTo(null)', 1),
        ("(5).CompareTo(3)", 1),
        ('string.Compare("a", "A")', -1),
        ('string.Compare("a", "A", true)', 0),
        ('string.Compare("a", "A", false)', -1),
        ('string.Compare("a", "A", StringComparison.OrdinalIgnoreCase)', 0),
        ('string.Compare("a", "A", StringComparison.CurrentCulture)', -1),
        ('string.Compare(null, "a")', -1),
        ('string.Compare("a", null, true)', 1),
        ('string.Compare(null, "a", true)', -1),
        ("string.Compare(null, null)", 0),
        ('string.Join("-", 1, 2)', "1-2"),
        ('string.Join("-", new [] {1, 2})', "1-2"),
        ('string.Join("-", "ab")', "ab"),
        ('string.Join(null, "a", "b")', "ab"),
        ('string.Concat("a", null, 1, true)', "a1True"),
        ('string.Concat(new [] {"a", "b"})', "ab"),
        ('string.Concat("ab")', "ab"),
        ('string.Concat(1, "b")', "1b"),
        ('string.IsNullOrEmpty("")', True),
        ('string.IsNullOrEmpty(" ")', False),
        ('string.IsNullOrWhiteSpace(" ")', True),
        ("string.IsNullOrWhiteSpace(null)", True),
        ('string.IsNullOrWhiteSpace("a")', False),
        ('string.Equals("a", "A", StringComparison.OrdinalIgnoreCase)', True),
        ('string.Equals("a", "A", StringComparison.Ordinal)', False),
        ('"a".Equals("A")', False),
        ('"a" + null + 1 + true', "a1True"),
        ('null + "a"', "a"),
    ]
)
def test_a_string_member_answers_as_dotnet_does(expression: str, expected: Any) -> None:
    _check(expression, expected)


@pytest.mark.parametrize("call", ["Substring(6)", "Substring(0 - 1)", "Substring(1, 5)", "Substring(2, 0 - 1)"])
def test_a_substring_outside_the_text_is_refused(call: str) -> None:
    assert _refusal(f'"Hello".{call}') == "Substring index and length must refer to a location within the string."


@_answers(
    [
        ("7 / 2", 3),
        ("7 / 1", 7),
        ("3m / 1", Decimal(3)),
        ("(0 - 7) / 2", -3),
        ("7 / (0 - 2)", -3),
        ("(0 - 7) / (0 - 2)", 3),
        ("0 / (0 - 2)", 0),
        ("7L / 2", runtime.Long(3)),
        ("7 / 2L", runtime.Long(3)),
        ("7.0 / 2", 3.5),
        ("1.50m / 2", Decimal("0.75")),
        ("3 / 1.50m", Decimal("2")),
        ("1.0 / 0", math.inf),
        ("(0 - 1.0) / 0", -math.inf),
        ("7 % 3", 1),
        ("(0 - 7) % 3", -1),
        ("7 % (0 - 3)", 1),
        ("7.5 % 2", 1.5),
        ("(0 - 7.5) % 2", -1.5),
        ("7.50m % 2", Decimal("1.50")),
        ("5L - 2", runtime.Long(3)),
        ("5 - 2L", runtime.Long(3)),
        ("5L + 2", runtime.Long(7)),
        ("5 + 2L", runtime.Long(7)),
        ("5L * 2", runtime.Long(10)),
        ("5 * 2L", runtime.Long(10)),
        ("-(5L)", runtime.Long(-5)),
        ("5L + 0.5", 5.5),
        ("Math.Ceiling(1.2)", 2.0),
        ("Math.Ceiling(1.20m)", Decimal(2)),
        ("Math.Floor(1.8)", 1.0),
        ("Math.Floor(1.80m)", Decimal(1)),
        ("Math.Truncate(0 - 1.8)", -1.0),
        ("Math.Truncate(1.80m)", Decimal(1)),
        ("Math.Round(2.5)", 2.0),
        ("Math.Round(5)", 5.0),
        ("Math.Round(3.5)", 4.0),
        ("Math.Round(1.256, 2)", 1.26),
        ("Math.Round(1.256m, 2)", Decimal("1.26")),
        ("Math.Round(2.5m)", Decimal(2)),
        ("Math.Max(1, 2)", 2),
        ("Math.Min(1, 2)", 1),
        ("Math.Abs(0 - 3)", 3),
        ("Math.Pow(2, 3)", 8.0),
        ("Math.Pow(0, 0 - 1)", math.inf),
        ("Math.Pow(0 - 10, 309)", -math.inf),
        ("Math.Pow(0 - 10, 400)", math.inf),
        ("Math.Sqrt(9)", 3.0),
        ("Math.Sqrt(0)", 0.0),
        ("Math.Sign(0 - 4)", -1),
        ("Math.Sign(0)", 0),
        ("Math.Sign(1)", 1),
        ("Math.Log(1)", 0.0),
        ("Math.Log(8, 2)", 3.0),
        ("Math.Log10(1000)", pytest.approx(3.0)),
        ("Math.Exp(0)", 1.0),
    ]
)
def test_arithmetic_answers_as_csharp_does(expression: str, expected: Any) -> None:
    actual = _evaluate(expression)
    assert actual == expected
    if isinstance(expected, (runtime.Long, int, float, Decimal)):
        assert type(actual) is type(expected)


@pytest.mark.parametrize(
    "expression", ["0.0 / 0", "Math.Sqrt(0 - 1)", "Math.Pow(0 - 8, 0.5)", "7.5 % 0", "double.NaN / 0"]
)
def test_an_undefined_double_is_nan(expression: str) -> None:
    assert math.isnan(_evaluate(expression))


@pytest.mark.parametrize("expression", ["1 / 0", "1 % 0", "1.5m / 0", "1 / 0m", "1.5m % 0", "1 % 0m", "0m % 0m"])
def test_an_integer_or_decimal_divided_by_zero_is_refused(expression: str) -> None:
    assert _refusal(expression) == "Attempted to divide by zero."


@_answers(
    [
        ("Convert.ToInt32(null)", 0),
        ("Convert.ToInt32(true)", 1),
        ("Convert.ToInt32(2.5)", 2),
        ("Convert.ToInt32(3.5)", 4),
        ('Convert.ToInt32(" 12 ")', 12),
        ("Convert.ToInt32(12L)", 12),
        ('Convert.ToInt64("12")', runtime.Long(12)),
        ("Convert.ToDouble(null)", 0.0),
        ('Convert.ToDouble("1.5")', 1.5),
        ("Convert.ToDecimal(null)", Decimal(0)),
        ('Convert.ToDecimal(" 1.50 ")', Decimal("1.50")),
        ('Convert.ToBoolean(" TRUE ")', True),
        ('Convert.ToBoolean("false")', False),
        ("Convert.ToBoolean(1)", True),
        ("Convert.ToBoolean(null)", False),
        ("Convert.ToString(null)", ""),
        ("Convert.ToString(true)", "True"),
        ("Convert.ToString(10, 2)", "1010"),
        ("Convert.ToString(10, 8)", "12"),
        ("Convert.ToString(10, 10)", "10"),
        ("Convert.ToString(255, 16)", "ff"),
        ('Convert.FromBase64String("a GVs\\nbG8=")', b"hello"),
        ('Convert.ToBase64String(Encoding.UTF8.GetBytes("hello"))', "aGVsbG8="),
        ('Convert.ToDateTime("2026-01-02").Day', 2),
        ("Convert.ToDateTime(DateTime.MinValue).Year", 1),
        ('int.Parse(" -12 ")', -12),
        ('Int32.Parse("12")', 12),
        ('DateTime.Parse("2026-01-02").Month', 1),
        ('int.Parse("2147483647")', 2147483647),
        ('int.Parse("-2147483648")', -2147483648),
        ('long.Parse("9223372036854775807")', runtime.Long(9223372036854775807)),
        ('double.Parse(" 1,234.5 ")', 1234.5),
        ('decimal.Parse(" 1,234.50 ")', Decimal("1234.50")),
        ('bool.Parse("True")', True),
        ("double.IsNaN(double.NaN)", True),
        ("double.IsInfinity(1.0)", False),
        ("double.IsInfinity(double.PositiveInfinity)", True),
        ("(int)2.9", 2),
        ("(int)(0 - 2.9)", -2),
        ("(long)3", runtime.Long(3)),
        ("(double)3", 3.0),
        ("(float)3", 3.0),
        ("(decimal)2.5", Decimal("2.5")),
        ('(string)"a"', "a"),
        ("(string)null", None),
        ("(JObject)null", None),
        ("(JArray)null", None),
        ("(object)null", None),
        ("(bool)true", True),
        ('(object)"a"', "a"),
        ("(new JArray(1, 2)).Count", 2),
        ("(new JArray(new [] {1, 2, 3})).Count", 3),
        ('(new JArray("ab")).Count', 1),
    ]
)
def test_a_conversion_gives_the_dotnet_value_and_type(expression: str, expected: Any) -> None:
    actual = _evaluate(expression)
    assert actual == expected
    if type(expected) in {int, runtime.Long, float, bool, Decimal}:
        assert type(actual) is type(expected)


_NOT_A_NUMBER = (
    "The input string 'x' was not in a correct format."
    "\r\n   at System.Number.ThrowFormatException[TChar](ReadOnlySpan`1 value)\r\n   at System.{0}.Parse(String s)"
)
_TOO_BIG = (
    "Value was either too large or too small for an {0}."
    "\r\n   at System.Number.ThrowOverflowException[TInteger]()\r\n   at System.{0}.Parse(String s)"
)
_NO_TEXT = "Value cannot be null. (Parameter 's')\r\n   at System.{0}.Parse(String s)"


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ('int.Parse("x")', _NOT_A_NUMBER.format("Int32")),
        ('long.Parse("x")', _NOT_A_NUMBER.format("Int64")),
        ('int.Parse("2147483648")', _TOO_BIG.format("Int32")),
        ('int.Parse("-2147483649")', _TOO_BIG.format("Int32")),
        ('long.Parse("9223372036854775808")', _TOO_BIG.format("Int64")),
        ("int.Parse(null)", _NO_TEXT.format("Int32")),
        ("double.Parse(null)", "Value cannot be null. (Parameter 's')"),
        ('double.Parse("x")', "The input string 'x' was not in a correct format."),
        ("decimal.Parse(null)", "Value cannot be null. (Parameter 's')"),
        ('decimal.Parse("x")', "The input string 'x' was not in a correct format."),
        ('Convert.ToBoolean("yes")', "String was not recognized as a valid Boolean."),
        ("(string)7", "Unable to cast object of type 'System.Int32' to type 'System.String'."),
        ("(string)7L", "Unable to cast object of type 'System.Int64' to type 'System.String'."),
        ("(string)true", "Unable to cast object of type 'System.Boolean' to type 'System.String'."),
        ("(string)1.5", "Unable to cast object of type 'System.Double' to type 'System.String'."),
        ("(string)1.5m", "Unable to cast object of type 'System.Decimal' to type 'System.String'."),
        ("(string)DateTime.MinValue", "Unable to cast object of type 'System.DateTime' to type 'System.String'."),
        ("(string)Guid.Empty", "Unable to cast object of type 'System.Object' to type 'System.String'."),
        ('(bool)"a"', "Unable to cast object of type 'System.String' to type 'System.Boolean'."),
        ('(int)"1"', "Unable to cast object of type 'System.String' to type 'System.Int32'."),
        ("(int)true", "Unable to cast object of type 'System.Boolean' to type 'System.Int32'."),
        ("(long)Guid.Empty", "Unable to cast object of type 'System.Object' to type 'System.Int64'."),
        ('(double)"1"', "Unable to cast object of type 'System.String' to type 'System.Double'."),
        ('(float)"1"', "Unable to cast object of type 'System.String' to type 'System.Single'."),
        ('(decimal)"1"', "Unable to cast object of type 'System.String' to type 'System.Decimal'."),
        ('(JObject)"a"', "Unable to cast object of type 'System.String' to type 'Newtonsoft.Json.Linq.JObject'."),
        ('(JArray)"a"', "Unable to cast object of type 'System.String' to type 'Newtonsoft.Json.Linq.JArray'."),
        ("(int)null", "Object reference not set to an instance of an object."),
        ("(bool)null", "Object reference not set to an instance of an object."),
    ],
)
def test_a_refused_conversion_says_what_dotnet_says(expression: str, message: str) -> None:
    assert _refusal(expression) == message


@_answers(
    [
        ('JObject.Parse("{\\"a\\": 1}")["a"]', 1),
        ('JObject.Parse("{\\"a\\": 1}")["b"]', None),
        ('JArray.Parse("[1, 2]").Count', 2),
        ('JToken.Parse("[1]").Count', 1),
        ("JToken.FromObject(5)", 5),
        ('JsonConvert.DeserializeObject("[1, 2]")', [1, 2]),
        ("JsonConvert.SerializeObject(new [] {1, 2})", "[1,2]"),
        ("JsonConvert.SerializeObject(new [] {1, 2}, Formatting.None)", "[1,2]"),
        ("JsonConvert.SerializeObject(new [] {1}, Formatting.Indented)", "[\r\n  1\r\n]"),
        ('new JObject(new JProperty("a", 1), new JProperty("b", 2))["b"]', 2),
        ('JObject.Parse("{\\"a\\": 1}").Property("a").Value', 1),
        ('JObject.Parse("{\\"a\\": 1}").Property("a").Name', "a"),
        ('JObject.Parse("{\\"a\\": 1}").Property("b")', None),
        ('JObject.Parse("{\\"a\\": 1, \\"b\\": 2}").Properties().Select(p => p.Name)', ["a", "b"]),
        ('JObject.Parse("{\\"a\\": {\\"b\\": 3}}").SelectToken("a.b")', 3),
        ('JObject.Parse("{\\"a\\": 1}").Remove("a")', True),
        ('JObject.Parse("{\\"a\\": 1}").Remove("b")', False),
        ('JObject.Parse("{\\"a\\": null}").Remove("a")', False),
        ('JObject.Parse("{\\"a\\": 1}")["a"].Type == JTokenType.Integer', True),
        ('JObject.Parse("{\\"a\\": 1.5}")["a"].Type == JTokenType.Float', True),
        ('JObject.Parse("{\\"a\\": true}")["a"].Type == JTokenType.Boolean', True),
        ('JObject.Parse("{\\"a\\": \\"x\\"}")["a"].Type == JTokenType.String', True),
        ('JObject.Parse("{\\"a\\": null}")["a"].Type == JTokenType.Null', True),
        ('JObject.Parse("{\\"a\\": []}")["a"].Type == JTokenType.Array', True),
        ('JObject.Parse("{\\"a\\": {}}")["a"].Type == JTokenType.Object', True),
        ('JObject.Parse("{\\"a\\": \\"12\\"}").Value<int>("a")', 12),
        ('JObject.Parse("{\\"a\\": 12}").Value<long>("a")', 12),
        ('JObject.Parse("{\\"a\\": 12}").Value<double>("a")', 12.0),
        ('JObject.Parse("{\\"a\\": 12}").Value<float>("a")', 12.0),
        ('JObject.Parse("{\\"a\\": 12}").Value<decimal>("a")', 12.0),
        ('JObject.Parse("{\\"a\\": 12}").Value<string>("a")', "12"),
        ('JObject.Parse("{\\"a\\": \\"true\\"}").Value<bool>("a")', True),
        ('JObject.Parse("{\\"a\\": null}").Value<int>("a")', None),
        ('JObject.Parse("{\\"a\\": 12}")["a"].Value<string>()', "12"),
        ('(new { a = 1, b = "x" }).a', 1),
        ('(new { a = 1, b = "x" }).ToString()', "{ a = 1, b = x }"),
        ('JsonConvert.SerializeObject(new { a = 1, b = "x" })', '{"a":1,"b":"x"}'),
    ]
)
def test_a_json_member_answers_as_newtonsoft_does(expression: str, expected: Any) -> None:
    _check(expression, expected) if expected is not None else _is_null(expression)


def _is_null(expression: str) -> None:
    assert _evaluate(expression) is None


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("JObject.Parse(null)", "Value cannot be null. (Parameter 'json')"),
        ('JObject.Parse("[1]")', "Error reading JObject from JsonReader. Current JsonReader item is not an object."),
        ('JArray.Parse("{}")', "Error reading JArray from JsonReader. Current JsonReader item is not an array."),
        ('JToken.Parse("[1,\\n x]")', "Expecting value. Path '', line 2, position 2."),
        ("Guid.Empty.Type", "Type is not defined for UUID."),
        ("(new { a = 1 }).b", "Unsupported expression member: b"),
        ('JObject.Parse("{}")?.eMail', "Unsupported expression member: eMail"),
        ('JObject.Parse("{}")?.eMail()', "Unsupported expression member: eMail"),
    ],
)
def test_a_json_member_refuses_as_newtonsoft_does(expression: str, message: str) -> None:
    assert _refusal(expression) == message


def test_base64_with_a_foreign_character_is_refused_rather_than_read_around() -> None:
    with pytest.raises(ValueError):
        _evaluate('Convert.FromBase64String("aGV!sbG8=")')


@_answers(
    [
        ("new int[2]", [0, 0]),
        ("new long[1]", [0]),
        ("new double[1]", [0.0]),
        ("new float[1]", [0.0]),
        ("new bool[1]", [False]),
        ("new char[1]", ["\0"]),
        ("new string[2]", [None, None]),
        ("new byte[2]", b"\0\0"),
        ("new Byte[2]", b"\0\0"),
        ("new Byte[] {1, 2}", b"\1\2"),
        ("new byte[] {1, 2}", b"\1\2"),
        ("new int[] {1, 2}", [1, 2]),
        ("new List<int>()", []),
        ("new List<int>(new [] {1, 2})", [1, 2]),
        ("new List<int> {1, 2}", [1, 2]),
        ("new Dictionary<string, int>().Count", 0),
        ("new TimeSpan(10000000).TotalSeconds", 1.0),
        ("new TimeSpan(1, 2, 3).ToString()", "01:02:03"),
        ("new TimeSpan(1, 2, 3, 4).ToString()", "1.02:03:04"),
        ("new TimeSpan(1, 2, 3, 4, 500).TotalMilliseconds", 93784500.0),
        ("Guid.Empty.ToString()", "00000000-0000-0000-0000-000000000000"),
        ('Guid.Parse("0f8fad5bd9cb469fa16570867728950e").ToString()', "0f8fad5b-d9cb-469f-a165-70867728950e"),
        ("BitConverter.ToString(new byte[] {1, 171})", "01-AB"),
    ]
)
def test_a_constructed_value_is_what_csharp_builds(expression: str, expected: Any) -> None:
    _check(expression, expected)
    assert repr(_evaluate(expression)) == repr(expected) or not isinstance(expected, list)


@_answers(
    [
        ('context.Variables["guid"].ToString()', "0f8fad5b-d9cb-469f-a165-70867728950e"),
        ('Guid.Parse("0f8fad5bd9cb469fa16570867728950e").ToString("n")', "0f8fad5bd9cb469fa16570867728950e"),
        ('Guid.Parse("0f8fad5bd9cb469fa16570867728950e").ToString("D")', "0f8fad5b-d9cb-469f-a165-70867728950e"),
        ('Guid.Parse("0f8fad5bd9cb469fa16570867728950e").ToString("B")', "{0f8fad5b-d9cb-469f-a165-70867728950e}"),
        ('Guid.Parse("0f8fad5bd9cb469fa16570867728950e").ToString("P")', "(0f8fad5b-d9cb-469f-a165-70867728950e)"),
        ("true.ToString()", "True"),
        ("false.ToString()", "False"),
        ('context.Variables["bytes"].ToString()', "System.Byte[]"),
        ("(new JArray(1)).ToString()", "[\r\n  1\r\n]"),
        ("(new JArray(1)).ToString(Formatting.None)", "[1]"),
        ('(new JObject(new JProperty("a", 1))).ToString(Formatting.None)', '{"a":1}'),
        ('context.Variables["money"].ToString()', "1.50"),
    ]
)
def test_a_value_becomes_the_text_dotnet_writes(expression: str, expected: Any) -> None:
    _check(expression, expected)


def test_an_unknown_guid_format_is_refused() -> None:
    message = 'Format string can be only "D", "d", "N", "n", "P", "p", "B", "b", "X" or "x".'
    assert _refusal('Guid.Empty.ToString("Z")') == message


def test_to_string_on_null_is_a_null_reference() -> None:
    assert _refusal('context.Variables["none"].ToString()') == "Object reference not set to an instance of an object."


@_answers(
    [
        ('WebUtility.UrlEncode("a b~!*()/&é")', "a+b%7E!*()%2F%26%C3%A9"),
        ("WebUtility.UrlEncode(null)", None),
        ('WebUtility.UrlDecode("a+b%7E")', "a b~"),
        ("WebUtility.UrlDecode(null)", None),
        ("WebUtility.HtmlEncode(\"<a href='x'>é&ÿ€</a>\")", "&lt;a href=&#39;x&#39;&gt;&#233;&amp;&#255;€&lt;/a&gt;"),
        ("WebUtility.HtmlEncode(null)", None),
        ('WebUtility.HtmlDecode("&lt;&#39;&eacute;")', "<'é"),
        ("WebUtility.HtmlDecode(null)", None),
        ('Uri.EscapeDataString("a b/~!é")', "a%20b%2F~%21%C3%A9"),
        ('Uri.EscapeUriString("a b/?q=~!*\'();:@&=+$,#[]é")', "a%20b/?q=~!*'();:@&=+$,#[]%C3%A9"),
        ('Uri.UnescapeDataString("a%20b+c")', "a b+c"),
        ('Encoding.UTF8.GetString(Encoding.UTF8.GetBytes("é"))', "é"),
        ("Encoding.UTF8.GetString(new byte[] {255})", "\ufffd"),
        ('Encoding.ASCII.GetBytes("aé")', b"a?"),
        ("Encoding.ASCII.GetString(new byte[] {97, 200})", "a?"),
        ("Encoding.ASCII.GetString(new byte[] {195, 169})", "??"),
        ('WebUtility.HtmlEncode("\u00a0\u0100")', "&#160;\u0100"),
    ]
)
def test_an_encoder_writes_what_dotnet_writes(expression: str, expected: Any) -> None:
    _check(expression, expected) if expected is not None else _is_null(expression)


@_answers(
    [
        ('Regex.IsMatch("Hello", "^h")', False),
        ('Regex.IsMatch("Hello", "^h", RegexOptions.IgnoreCase)', True),
        ('Regex.IsMatch("a\\nb", "^b", RegexOptions.Multiline)', True),
        ('Regex.IsMatch("a\\nb", "a.b", RegexOptions.Singleline)', True),
        ('Regex.Split("a1B2c", "[0-9]")', ["a", "B", "c"]),
        ('Regex.Split("aXbxc", "x", RegexOptions.IgnoreCase)', ["a", "b", "c"]),
        ('Regex.Replace("abc", "b", "[$0]")', "a[b]c"),
        ('Regex.Replace("abc", "b", "[$&]")', "a[b]c"),
        ('Regex.Replace("abc", "b", "[$$]")', "a[$]c"),
        ('Regex.Replace("abc", "b", "[$`]")', "a[a]c"),
        ('Regex.Replace("abc", "b", "[$\']")', "a[c]c"),
        ('Regex.Replace("abc", "b", "[$_]")', "a[abc]c"),
        ('Regex.Replace("abc", "b", "[$+]")', "a[b]c"),
        ('Regex.Replace("abc", "(b)(c)", "$+$2$1")', "accb"),
        ('Regex.Replace("abc", "(b)(z)?", "[$+$2]")', "a[]c"),
        ('Regex.Replace("abc", "(?<mid>b)", "[${mid}]")', "a[b]c"),
        ('Regex.Replace("abc", "(b)", "[${1}]")', "a[b]c"),
        ('Regex.Replace("abc", "b", "[$9${no}]")', "a[$9${no}]c"),
        ('Regex.Replace("aBc", "b", "-", RegexOptions.IgnoreCase)', "a-c"),
        ('Regex.Match("abc", "b(c)").Groups[1].Value', "c"),
        ('Regex.Match("aBc", "b", RegexOptions.IgnoreCase).Success', True),
        ('Regex.Match("abc", "z").Success', False),
        ('Regex.Match("abc", "(?<Mid>b)").Groups["Mid"].Value', "b"),
        ('Regex.Match("abc", "(a)(b)").Groups.Count', 3),
        ('new StringBuilder("abc").Length', 3),
        ('new Regex("^h").IsMatch("Hello")', False),
        ('new Regex("^h", RegexOptions.IgnoreCase).IsMatch("Hello")', True),
        ('new Regex("L", RegexOptions.IgnoreCase).Replace("Hello", "-")', "He--o"),
        ('new Regex("L", RegexOptions.IgnoreCase).Split("Helo")', ["He", "o"]),
        ('new Regex("L", RegexOptions.IgnoreCase).Match("Hello").Value', "l"),
    ]
)
def test_a_regex_answers_as_dotnet_does(expression: str, expected: Any) -> None:
    _check(expression, expected)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ('Regex.IsMatch(null, "a")', "Regex.IsMatch input cannot be null."),
        ('Regex.Match(null, "a")', "Value cannot be null. (Parameter 'input')"),
    ],
)
def test_a_regex_refuses_a_null_input(expression: str, message: str) -> None:
    assert _refusal(expression) == message


@_answers(
    [
        ('context.Variables["text"]?.Contains("ell")', True),
        ('context.Variables["text"]?.Equals("Hello")', True),
        ('context.Variables["n"]?.ToString()', "7"),
        ('context.Variables["text"]?.StartsWith("H")', True),
        ('context.Variables["text"]?.EndsWith("H")', False),
        ('context.Variables["text"]?.ToUpper()', "HELLO"),
        ('context.Variables["text"]?.ToLower()', "hello"),
        ('" a "?.Trim()', "a"),
        ('"a,b"?.Split(",")', ["a", "b"]),
        ('context.Variables["text"]?.Length', 5),
        ("(new [] {1, 2})?.Count", 2),
        ("(new { a = 1 })?.a", 1),
        ("(new { aB = 1 })?.aB", 1),
        ('JObject.Parse("{\\"a\\": 1}")?.ContainsKey("a")', True),
        ('context.Request.Headers?.GetValueOrDefault("a", "z")', "z"),
        ('context.Variables["none"]?.Length', None),
        ('context.Variables["none"]?.ToUpper()', None),
        ("(new [] {1, 2})?[1]", 2),
        ('context.Variables["none"]?[1]', None),
        ('context.Variables["none"] ?? "x"', "x"),
        ('context.Variables["text"] ?? "x"', "Hello"),
        ('context.Request.Headers?.ContainsKey("a")', False),
        ('"x"?.AsJwt()', None),
        ('JObject.Parse("{\\"a\\": 1}")?.Value<string>("a")', "1"),
    ]
)
def test_a_null_conditional_member_reaches_the_same_member(expression: str, expected: Any) -> None:
    _check(expression, expected) if expected is not None else _is_null(expression)


# --- values built outside an expression ------------------------------------


def _basic(credentials: str, scheme: str = "Basic") -> str:
    return f"{scheme} {base64.b64encode(credentials.encode()).decode()}"


@pytest.mark.parametrize("scheme", ["Basic", "basic", " BASIC  "])
def test_basic_credentials_split_at_the_last_colon(scheme: str) -> None:
    parsed = runtime._as_basic(_basic("us:p:w", scheme))

    assert parsed is not None and (parsed.UserId, parsed.Password) == ("us:p", "w")


@pytest.mark.parametrize(
    "header",
    [None, "", "Basic", "Basic ", _basic("a:b", "Bearer"), _basic("nocolon"), "Basic YTpi*", "Basic /w=="],
)
def test_a_header_that_holds_no_basic_credentials_gives_null(header: str | None) -> None:
    assert runtime._as_basic(header) is None


def test_a_jwt_shows_its_claims_and_header() -> None:
    claims = {"jti": 9, "sub": "me", "iss": "us", "aud": "api", "exp": 60, "nbf": 30, "iat": 0, "n": 1, "z": None}
    token = jwt.encode({**claims, "roles": ["a", 2]}, "k" * 32, algorithm="HS256")

    parsed = runtime._as_jwt(f"Bearer {token} ")

    assert parsed is not None
    assert (parsed.Raw, parsed.Id, parsed.Subject, parsed.Issuer) == (token, "9", "me", "us")
    assert (parsed.Type, parsed.Algorithm, parsed.Audiences) == ("JWT", "HS256", ["api"])
    assert parsed.IssuedAt == datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    assert parsed.NotBefore == datetime.datetime(1970, 1, 1, 0, 0, 30, tzinfo=datetime.UTC)
    assert parsed.ExpirationTime == datetime.datetime(1970, 1, 1, 0, 1, tzinfo=datetime.UTC)
    assert parsed.Claims["roles"] == ["a", "2"] and parsed.Claims["n"] == ["1"]
    assert "z" not in parsed.Claims


def test_a_jwt_without_the_registered_claims_has_nulls_and_empty_text() -> None:
    parsed = runtime.JwtValue({"exp": True, "nbf": "soon"}, "raw")

    assert (parsed.Id, parsed.Type, parsed.Algorithm) == (None, None, None)
    assert (parsed.ExpirationTime, parsed.NotBefore, parsed.IssuedAt) == (None, None, None)
    assert (parsed.Subject, parsed.Issuer, parsed.Audiences) == ("", "", [])
    assert runtime.JwtValue({"aud": ["a", 1]}, "raw").Audiences == ["a", "1"]


def test_an_expired_token_for_another_audience_can_still_be_read() -> None:
    token = jwt.encode({"exp": 1, "aud": "other", "sub": "me"}, "k" * 32, algorithm="HS256")

    parsed = runtime._as_jwt(token)

    assert parsed is not None and parsed.Subject == "me"
    assert _evaluate('"not a token".AsJwt()?.Subject') is None


def test_random_stays_inside_its_bounds() -> None:
    dice = runtime._RandomInstance(1)

    assert {dice.Next(3) for _ in range(200)} == {0, 1, 2}
    assert {dice.Next(5, 7) for _ in range(200)} == {5, 6}
    assert dice.Next(4, 4) == 4
    assert all(0 <= dice.Next() < 2**31 - 1 for _ in range(50))
    assert max(dice.Next() for _ in range(200)) > 2**30
    assert 0 <= dice.NextDouble() < 1
    assert [runtime._RandomInstance(7).Next(1000) for _ in range(2)] == [runtime._RandomInstance(7).Next(1000)] * 2


def test_a_collection_grows_by_what_is_added() -> None:
    items: list[Any] = [1]
    runtime._collection_add(items, 2)
    owner: dict[str, Any] = {}
    runtime._collection_add(owner, "a", 1)

    assert (items, owner) == ([1, 2], {"a": 1})
    for target, arguments in ((owner, ("b",)), (5, (1,)), (5, (1, 2))):
        with pytest.raises(ValueError, match=r"^Add is only supported on lists, arrays and JObject\.$"):
            runtime._collection_add(target, *arguments)


def test_removing_an_item_from_a_list_says_whether_it_was_there() -> None:
    items = [1, 2, 1]

    assert runtime._csharp_remove(items, 1) is True
    assert runtime._csharp_remove(items, 9) is False
    assert items == [2, 1]


def test_a_dictionary_copies_its_source_and_refuses_a_missing_key() -> None:
    source = {"a": 1}
    copy = runtime._new_dict(source)
    copy["b"] = 2

    assert source == {"a": 1}
    assert (copy.Keys, copy.Values) == (["a", "b"], [1, 2])
    assert (copy.ContainsKey("a"), copy.ContainsKey("z")) == (True, False)
    assert (copy.ContainsValue(2), copy.ContainsValue(9)) == (True, False)
    assert (copy.GetValueOrDefault("a", 5), copy.GetValueOrDefault("z", 5), copy.GetValueOrDefault("z")) == (1, 5, None)
    assert runtime._new_dict("not a dictionary") == {}
    with pytest.raises(runtime.MissingKey) as missing:
        copy["z"]
    assert (missing.value.args, missing.value.dictionary) == (("z",), "")


def test_a_property_reads_and_writes_the_object_that_owns_it() -> None:
    owner = runtime._JsonObject(runtime._JsonProperty("a", 1))
    bound = owner.Property("a")
    assert bound is not None

    bound.Value = 2

    assert (owner["a"], bound.Value, json.dumps(bound)) == (2, 2, '{"a": 2}')


def test_a_missing_member_of_an_anonymous_object_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="^gone$"):
        _ = runtime._new_anonymous(("a", 1)).gone


@pytest.mark.parametrize("member", ["_private", 7])
def test_a_null_conditional_member_must_be_a_public_name(member: Any) -> None:
    with pytest.raises(ValueError, match="^Private expression members are not accessible$"):
        runtime._public_member(member)


@pytest.mark.parametrize("bounds", [runtime._INT32_RANGE, runtime._INT64_RANGE], ids=["int", "long"])
def test_try_parse_writes_the_number_or_zero(bounds: tuple[int, int]) -> None:
    written: dict[str, Any] = {}
    parse = runtime._bind_try_parse(bounds)(None, written.__setitem__)  # type: ignore[arg-type]

    assert parse(" +12 ", "n") is True and written == {"n": 12}
    for refused in ("x", "1.5", None, "", str(2**63), str(-(2**63) - 1)):
        assert parse(refused, "n") is False and written == {"n": 0}


def test_try_parse_accepts_the_whole_range_of_its_type() -> None:
    for number in (2**31 - 1, -(2**31)):
        assert runtime._csharp_try_parse(number, runtime._INT32_RANGE) == (True, number)
    for number in (2**31, -(2**31) - 1):
        assert runtime._csharp_try_parse(number, runtime._INT32_RANGE) == (False, 0)


def test_random_without_bounds_covers_every_non_negative_int_but_the_largest(monkeypatch: pytest.MonkeyPatch) -> None:
    dice = runtime._RandomInstance()
    monkeypatch.setattr(dice, "_random", type("Recorder", (), {"randrange": staticmethod(lambda *bounds: bounds)}))

    assert dice.Next() == (0, 2**31 - 1)


def test_long_parse_can_be_passed_as_a_method() -> None:
    assert runtime._Int64Namespace.Parse("12") == 12


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ('throw new Exception("no key");', "no key"),
        ("throw new Exception();", "Exception of type 'System.Exception' was thrown."),
        ('if (context.Request.Method == "GET") { throw new Exception("no"); } else { return 1; }', "no"),
        ('if (context.Request.Method == "PUT") { return 1; } throw new Exception("no");', "no"),
        ("throw null;", "Object reference not set to an instance of an object."),
    ],
)
def test_throw_fails_the_expression_with_the_message(statement: str, message: str) -> None:
    request = PolicyRequest(method="GET", path="/api", query={}, headers={}, variables={})
    with pytest.raises(ValueError) as refused:
        evaluate_apim_expression(f"@{{ {statement} }}", build_expression_context(request))
    assert str(refused.value) == f"Expression evaluation failed. {message}"


def test_an_exception_keeps_its_message() -> None:
    assert (str(runtime._ExpressionException("a")), runtime._ExpressionException("a").Message) == ("a", "a")


def test_an_out_variable_cannot_be_private() -> None:
    parse = runtime.build_environment(None, {})["_try_parse_int32"]  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="^out variables cannot start with an underscore$"):
        parse("1", "_n")  # type: ignore[operator]


def test_a_null_conditional_call_can_run_a_member_of_an_anonymous_object() -> None:
    assert runtime._csharp_null_call(runtime._new_anonymous(("run", lambda: 5)), "run") == 5
