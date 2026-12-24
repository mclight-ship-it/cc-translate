"""Local consistency checks on the two displayed strings, not translation quality."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Literal


_Kind = Literal["number", "amount", "percent", "time", "unit", "placeholder"]
_Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Issue:
    """Half-open Python string offsets. A missing occurrence has no span."""

    kind: _Kind
    source_span: _Span | None
    target_span: _Span | None


@dataclass(frozen=True, slots=True)
class CheckResult:
    issues: tuple[Issue, ...]
    skipped: bool
    checked: bool


@dataclass(frozen=True, slots=True)
class _Value:
    kind: _Kind
    denomination: str
    value: str
    # Count equal occurrences together, but keep their individual highlights.
    span: _Span = field(compare=False)


def _aliases(*rows: str) -> dict[str, str]:
    names = {}
    for row in rows:
        canonical, *aliases = row.split("|")
        for name in (canonical, *aliases):
            names[name] = canonical
    return names


_CURRENCIES = _aliases(
    "usd|$|us$|us $|us dollar|us dollars|dollar|dollars|美元|美金",
    "cny|rmb|¥|cn¥|yuan|renminbi|人民币|人民幣|元",
    "eur|€|euro|euros|欧元|歐元",
    "gbp|£|pound sterling|pounds sterling|英镑|英鎊",
    "jpy|yen|日元|日圆|日圓",
    "hkd|hk$|港元|港币|港幣",
    "cad|ca$|加元", "aud|au$|澳元", "twd|nt$|新台币|新臺幣",
)
_UNITS = _aliases(
    "kg|kgs|kilogram|kilograms|千克|公斤", "g|gram|grams|克",
    "mg|milligram|milligrams|毫克", "lb|lbs|pound|pounds|磅", "oz|ounce|ounces|盎司",
    "km|kilometer|kilometers|kilometre|kilometres|公里|千米",
    "m|meter|meters|metre|metres|米|公尺", "mi|mile|miles|英里",
    "cm|centimeter|centimeters|centimetre|centimetres|厘米|公分",
    "mm|millimeter|millimeters|millimetre|millimetres|毫米",
    "ft|feet|foot|英尺", "inch|inches|英寸",
    "km/h|kmh|kph|公里/小时|千米/小时", "mph|英里/小时",
    "l|liter|liters|litre|litres|升", "ml|milliliter|milliliters|millilitre|millilitres|毫升",
    "°c|℃|° c|degrees celsius|摄氏度|攝氏度", "°f|℉|° f|degrees fahrenheit|华氏度|華氏度",
    "h|hr|hrs|hour|hours|小时|小時", "min|mins|minute|minutes|分钟|分鐘",
    "s|sec|secs|second|seconds|秒|秒钟", "ms|millisecond|milliseconds|毫秒",
    "day|days|天", "week|weeks|周|星期",
    "kb|千字节", "mb|兆字节", "gb|吉字节", "tb|太字节",
)
_PERCENTS = ("%", "percent", "per cent")


def _quantity(label: str) -> tuple[_Kind, str]:
    if label in _CURRENCIES:
        return "amount", _CURRENCIES[label]
    if label in _UNITS:
        return "unit", _UNITS[label]
    if label == "百分之" or label in _PERCENTS:
        return "percent", ""
    return "number", ""


def _alternatives(names) -> str:
    return "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))


# Only 1:1 substitutions: even a ligature, emoji or combining mark before a
# value must leave the match offsets valid in the *original* string.
_WIDTH = {n: n - 0xFEE0 for n in range(0xFF01, 0xFF5F) if chr(n) != "，"}
_WIDTH.update(str.maketrans("−￥\u00a0\u202f\u2009\u3000", "-¥    "))

_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
          r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_IGNORE = rf"""
    ```(?s:.*?)(?:```|\Z) | `[^`\n]*(?:`|$)
    | (?:https?://|ftp://|www\.)[^\s<>，。！？；、]+
    | (?<![\w.-])(?:[\w-]{{1,63}}\.)+[a-z]{{2,16}}[/?\#][^\s<>，。！？；、]*
    | (?<![\w.])[\w.+%-]{{1,64}}@[\w.-]+\.[a-z]{{2,16}}
    | \b(?:{_MONTH}[ \t]+(?:\d{{4}}|{_DAY})|{_DAY}[ \t]+{_MONTH})(?!\w)
        (?:,?[ \t]*\d{{4}}\b)?
    | ^[ \t]*(?:\d{{1,4}}[.)、](?!\d)|\(\d{{1,4}}\)|\[\d{{1,4}}\])(?=.)
    | (?<!\w)(?:\(\d{{1,4}}\)|\[\d{{1,4}}\]|\d{{1,4}}[)、])
"""
_NAME = r"(?:[a-z_][\w.]{0,95}|\d{1,5})"
_PLACEHOLDER = rf"""
    (?<![\\{{])(?:\{{\{{[ \t]*{_NAME}[ \t]*\}}\}}|\$?\{{{_NAME}(?::[+.,\d-]{{0,12}}[a-z%])?\}})(?!\}})
    | (?<![%\d])%(?:(?:\d{{1,2}}\$|\({_NAME}\))?[-+0]?\d{{0,3}}(?:\.\d{{1,2}})?[sdifuxg@]
                   |[1-9]\d?)(?!\w)
"""

# Consume a *whole* numeric run before validating it. Never retry at every
# digit of a bad date, version, localized decimal or unusually long literal.
_PREFIX = _alternatives([*_CURRENCIES, "百分之"])
_SUFFIX = _alternatives([*_CURRENCIES, *_UNITS, *_PERCENTS])
_HAN_DIGIT = r"[零〇一二两兩三四五六七八九十百千万萬亿億]"
_WORD = rf"""
    百分之(?={_HAN_DIGIT})
    | (?:{_HAN_DIGIT}|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand)\b)
      [ \t]*(?P<classifier>{_SUFFIX}|个|個|件|位|人|次|本|只|项|张)(?!\w)
"""
_TOKEN = re.compile(rf"""
    (?P<ignore>{_IGNORE})
    | (?P<placeholder>{_PLACEHOLDER})
    | (?:(?P<sign>[+-])[ \t]*)?
      (?:(?P<prefix>{_PREFIX})[ \t]*(?:(?P<inner_sign>[+-])[ \t]*)?)?
      (?P<raw>\.?\d+(?:[.,:/~'’–—至到-]\d+|[ ，]\d{{3}}(?!\d))*)
      # In 'USD 5 USD 6', don't take the next prefix as a second label.
      (?:[ \t]*(?P<suffix>{_SUFFIX})(?!\w)(?(prefix)(?![ \t]*[+-]?\d)))?
    | (?P<word>{_WORD})
""", re.ASCII | re.IGNORECASE | re.MULTILINE | re.VERBOSE)

_DECIMAL = re.compile(r"(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d+)?|\.\d+")
_CLOCK = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?")
_BEFORE = re.compile(
    r"[\w./\\@#=+-]$|(?:[#=/\\]|第|编号|版本|日期|负|零下|下午|上午|中午|晚上|凌晨|早上"
    r"|\b(?:step|chapter|section|page|version|build|week|year|date|dated|no\.?|minus|negative|am|pm))[\t :]*$"
    r"|\d[ \t]*[-–—/~][ \t]*$", re.ASCII | re.IGNORECASE)
_AFTER = re.compile(
    r"[\w/\\@=]|[ \t]*(?:[-–—/~][ \t]*\d|(?:[ap]\.?m|utc|gmt|[ecmp][sd]t)\b)",
    re.ASCII | re.IGNORECASE)
_UNPARSED_SUFFIX = re.compile(
    r"[ \t]*(?:[年月日号號时時点點分折成十百千万萬亿億兆‰]|(?:thousand|million|billion|trillion|[kmb]n?)\b)",
    re.ASCII | re.IGNORECASE)


def _parse(match: re.Match[str]) -> _Value | None:
    start, end = match.span()
    text, raw = match.string, match["raw"]
    if (len(raw) > 64 or _BEFORE.search(text, max(0, start - 16), start)
            or _AFTER.match(text, end)):
        return None

    prefix = (match["prefix"] or "").lower()
    suffix = (match["suffix"] or "").lower()
    sign = match["sign"] or match["inner_sign"] or ""
    if match["sign"] and match["inner_sign"]:
        return None
    if match["sign"] and text[start + 1].isspace() and not text[max(0, start - 16):start].strip():
        return None  # possible list bullet
    if ":" in raw:
        clock = _CLOCK.fullmatch(raw)
        if sign or prefix or suffix or not clock:
            return None
        value = f"{clock[1].zfill(2)}:{clock[2]}:{clock[3] or '00'}"
        return _Value("time", "", value, match.span())

    if not suffix and _UNPARSED_SUFFIX.match(text, end):
        return None
    raw = raw.replace("，", ",")
    if not _DECIMAL.fullmatch(raw):
        return None
    # Exact decimal equality without float rounding or integer-size limits.
    whole, _, fraction = raw.partition(".")
    integer = whole.replace(",", "").lstrip("0") or "0"
    value = sign + integer + "." + fraction.rstrip("0")
    if prefix and suffix and (prefix not in _CURRENCIES
                              or _CURRENCIES[prefix] != _CURRENCIES.get(suffix)):
        return None
    kind, denomination = _quantity(prefix or suffix)
    if kind != "percent" and re.fullmatch(r"[1-9]\d{0,2}\.\d{3}", raw):
        return None  # a decimal point or a localized thousands separator
    if kind == "amount" and start and text[start - 1] == "(" and text[end:end + 1] == ")":
        return None  # accounting notation
    if suffix in ("kb", "mb", "gb", "tb") and match["suffix"].endswith("b"):
        return None  # bits vs bytes
    if kind == "number" and len(whole) > 1 and whole.startswith("0"):
        return None  # identifiers and ambiguous short dates
    return _Value(kind, denomination, value, match.span())


def _scan(text: str) -> tuple[list[_Value], bool, set[tuple[_Kind, str]]]:
    values = []
    words = set()
    skipped = False
    for match in _TOKEN.finditer(text.translate(_WIDTH)):
        if match["ignore"] is not None:
            skipped |= bool(re.search(r"[\d{$%]", match[0]))
        elif match["placeholder"] is not None:
            original = text[match.start():match.end()]
            values.append(_Value("placeholder", "", original, match.span()))
        elif match["word"] is not None:
            # "five kg and 2 kg" vs "5 公斤和二千克" has no safe digit pair.
            words.add(_quantity((match["classifier"] or "百分之").lower()))
            skipped = True
        elif (item := _parse(match)) is not None:
            values.append(item)
        else:
            skipped = True
    return values, skipped, words


def _excess(items: list[_Value], other: list[_Value]) -> dict[_Kind, list[_Value]]:
    """Cancel earliest equal occurrences, independent of sentence order."""
    available = Counter(other)
    excess = defaultdict(list)
    for item in items:
        if available[item]:
            available[item] -= 1
        else:
            excess[item.kind].append(item)
    return excess


def check_translation(source: str, target: str) -> CheckResult:
    """Compare displayed text, with caller-masked code replaced by spaces.

    checked means at least one reliable comparison, not necessarily full
    coverage: skipped may also be true. No evidence sets neither flag.
    """
    left, left_skipped, left_words = _scan(source)
    right, right_skipped, right_words = _scan(target)
    missing = _excess(left, right)
    added = _excess(right, left)
    checked = len(left) > sum(map(len, missing.values()))
    skipped = left_skipped or right_skipped
    kinds = missing.keys() | added.keys()
    # A bare number may just be the counterpart of a dropped currency/unit.
    unbalanced = any(len(missing.get(k, ())) != len(added.get(k, ()))
                     for k in kinds - {"placeholder"})
    words = left_words | right_words
    issues = []
    for kind in kinds:
        a, b = missing.get(kind, []), added.get(kind, [])
        if (len(a) == len(b) == 1 and a[0].denomination == b[0].denomination
                and (kind, a[0].denomination) not in words
                and not (kind == "number" and unbalanced)):
            issues.append(Issue(kind, a[0].span, b[0].span))
        elif kind == "placeholder" and not (a and b):
            issues.extend(Issue(kind, item.span, None) for item in a)
            issues.extend(Issue(kind, None, item.span) for item in b)
        else:
            # Reformatting, words or conversions can change the number of
            # numeric tokens. Neither their order nor proximity is evidence.
            skipped = True
    issues.sort(key=lambda issue: issue.source_span or (len(source), 0))
    return CheckResult(tuple(issues), skipped, checked or bool(issues))
