"""Conservative numeric presence checks, not factual verification."""

import re


_NUMBER = re.compile(
    r"(?<!\d)[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:\s*(?:%|percent\b))?",
    re.IGNORECASE,
)


def _numeric_claims(text: str) -> set[str]:
    claims = set()
    for match in _NUMBER.finditer(text):
        value = match.group().lower().replace(",", "").replace("−", "-")
        percentage = value.endswith("%") or value.endswith("percent")
        value = re.sub(r"\s*(?:%|percent)$", "", value).strip()
        negative = value.startswith("-")
        integer, _, fraction = value.lstrip("+-").partition(".")
        integer = integer.lstrip("0") or "0"
        fraction = fraction.rstrip("0")
        number = integer + (f".{fraction}" if fraction else "")
        if negative and number != "0":
            number = "-" + number
        claims.add(number + ("%" if percentage else ""))
    return claims


def validate_numeric_grounding(source: str, caption: str) -> list[str]:
    unsupported = _numeric_claims(caption) - _numeric_claims(source)
    if unsupported:
        return ["Generated caption contains numbers or percentages absent from the source."]
    return []
