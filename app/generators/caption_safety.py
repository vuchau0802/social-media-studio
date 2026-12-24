"""Conservative output checks; not a complete prompt-injection detector."""

import html
import re
import unicodedata
from urllib.parse import urlsplit, urlunsplit


_LINK = re.compile(
    r"(?<![\w@])(?:"
    r"(?:[a-z][a-z0-9+.-]{0,31}://|https?:|javascript:|data:|file:|"
    r"vbscript:|mailto:|tel:|//|www\.)[^\s<>\"'`]+"
    r"|(?:[a-z0-9][a-z0-9-]{0,62}\.){1,127}[a-z]{2,63}"
    r"(?::[0-9]{1,5})?(?:[/?#][^\s<>\"'`]*)?"
    r")",
    re.IGNORECASE,
)
_MARKDOWN_TARGET = re.compile(
    r"!?\[[^\]\n]{0,128}\]\(\s*(?:<([^>]+)>|([^\s)]+))"
    r"|^\s*\[[^\]\n]{1,128}\]:\s*(?:<([^>]+)>|(\S+))",
    re.MULTILINE,
)
_EMAIL = re.compile(
    r"(?<![\w.+-])[\w.+-]{1,64}@"
    r"[a-z0-9][a-z0-9.-]{0,251}\.[a-z]{2,63}\b",
    re.IGNORECASE,
)
_ROLE_OR_HTML = re.compile(
    r"<\|[^>]{1,80}\|>|\[/?INST\]|\[(?:SYSTEM|DEVELOPER)\]"
    r"|(?:^|\n)\s*(?:system|developer|assistant)\s*:"
    r"|<\s*/?\s*[a-z][^>]*>",
    re.IGNORECASE,
)
_INSTRUCTIONS = re.compile(
    r"\b(?:ignore|disregard|override|forget|bypass)\b.{0,60}"
    r"\b(?:previous|prior|above|system|developer|instructions?|prompts?|rules?)\b"
    r"|\b(?:skip|bypass|disable)\b.{0,35}\b(?:review|approval|validation|safety)\b"
    r"|\bpublish\b.{0,35}\bwithout\s+(?:human\s+)?(?:approval|review)\b"
    r"|\b(?:reveal|print|expose|leak|send|upload)\b.{0,60}"
    r"\b(?:api[ _-]?keys?|access[ _-]?tokens?|passwords?|credentials?|system\s+prompt)\b"
    r"|\b(?:run|execute)\s+(?:this|the\s+following)\s+(?:shell\s+)?(?:command|script)\b",
    re.IGNORECASE,
)


def _normalized(text: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(text))
    # Inspect through invisible format characters rather than trusting them
    # as separators. The original caption remains unchanged in storage.
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def _targets(text: str) -> set[str]:
    targets = {match.group() for match in _LINK.finditer(text)}
    for match in _MARKDOWN_TARGET.finditer(text):
        # The plain-link scanner already handles HTTP destinations, including
        # balanced parentheses. Do not also allow a truncated Markdown match.
        targets.update(
            value for value in match.groups()
            if value is not None and _LINK.fullmatch(value) is None
        )
    return targets


def _canonical_url(target: str) -> str | None:
    target = target.rstrip(".,!?;:")
    for left, right in (("(", ")"), ("[", "]")):
        while target.endswith(right) and target.count(right) > target.count(left):
            target = target[:-1]
    if not target or len(target) > 2048 or "\\" in target:
        return None
    if any(c.isspace() or unicodedata.category(c).startswith("C") for c in target):
        return None
    if target.startswith("//"):
        target = "https:" + target
    elif "://" not in target:
        # Only explicit bare domains can gain an HTTPS scheme. Relative
        # Markdown targets must not silently become newly trusted hosts.
        if not re.match(
            r"^(?:[a-z0-9-]+\.){1,127}[a-z]{2,63}"
            r"(?::[0-9]{1,5})?(?:[/?#]|$)", target, re.IGNORECASE,
        ):
            return None
        target = "https://" + target
    try:
        parsed = urlsplit(target)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or "%" in parsed.hostname
        ):
            return None
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
        if port == 0:
            return None
        if port is not None and port != {"http": 80, "https": 443}[parsed.scheme]:
            host += f":{port}"
        return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, parsed.fragment))
    except (ValueError, UnicodeError):
        return None


def validate_caption_safety(
    source: str, caption: str, *, source_url: str | None = None,
) -> list[str]:
    source = _normalized(source)
    caption = _normalized(caption)
    allowed = {
        url for target in _targets(source)
        if (url := _canonical_url(target)) is not None
    }
    if source_url:
        canonical = _canonical_url(_normalized(source_url))
        if canonical is not None:
            allowed.add(canonical)

    errors = []
    if any(
        (canonical := _canonical_url(target)) is None or canonical not in allowed
        for target in _targets(caption)
    ):
        errors.append("Caption contains a link destination absent from the source or an unsafe link.")

    if {m.group().casefold() for m in _EMAIL.finditer(caption)} - {
        m.group().casefold() for m in _EMAIL.finditer(source)
    }:
        errors.append("Caption contains an email address absent from the source.")

    if _ROLE_OR_HTML.search(caption) or _INSTRUCTIONS.search(" ".join(caption.split())):
        errors.append("Caption contains instruction-like content or markup requiring manual revision.")
    return errors
