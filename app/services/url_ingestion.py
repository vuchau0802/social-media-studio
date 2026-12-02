import ipaddress
import re
import socket
import time
from dataclasses import dataclass
from html.parser import HTMLParser

import httpx

MAX_SOURCE_BYTES = 1024 * 1024
MAX_REDIRECTS = 3


class SourceFetchError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class FetchedPost:
    markdown: str
    source_url: str


class ArticleTextParser(HTMLParser):
    IGNORED = {"script", "style", "noscript", "svg", "nav", "header", "footer"}
    BLOCKS = {"article", "main", "p", "div", "section", "li", "h1", "h2", "h3", "h4", "br"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.article_parts = []
        self.hidden_depth = 0
        self.article_depth = 0

    def append(self, value: str):
        if self.hidden_depth:
            return
        self.parts.append(value)
        if self.article_depth:
            self.article_parts.append(value)

    def handle_starttag(self, tag, attrs):
        if tag == "article":
            self.article_depth += 1
        if tag in self.IGNORED:
            self.hidden_depth += 1
        if tag in self.BLOCKS:
            self.append("\n\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCKS:
            self.append("\n\n")
        if tag in self.IGNORED:
            self.hidden_depth = max(0, self.hidden_depth - 1)
        if tag == "article":
            self.article_depth = max(0, self.article_depth - 1)

    def handle_data(self, data):
        self.append(data)

    def text(self) -> str:
        article = "".join(self.article_parts).strip()
        text = article or "".join(self.parts)
        text = re.sub(r"[ \t]+", " ", text)
        return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _public_address(url: httpx.URL) -> str:
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError("Source URL must use HTTP or HTTPS.")
    if url.username or url.password:
        raise ValueError("Source URLs must omit embedded credentials.")

    try:
        addresses = socket.getaddrinfo(
            url.raw_host.decode("ascii"), url.port, type=socket.SOCK_STREAM,
        )
    except socket.gaierror:
        raise SourceFetchError("Could not resolve the source host.") from None
    if not addresses:
        raise SourceFetchError("Could not resolve the source host.")

    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global:
            raise ValueError("Source URL must resolve only to public internet addresses.")

    # Prefer IPv4 where available. Connect to the checked IP to prevent DNS rebinding.
    addresses.sort(key=lambda address: address[0] != socket.AF_INET)
    return addresses[0][4][0]


def fetch_post_url(source_url: str) -> FetchedPost:
    try:
        current = httpx.URL(source_url).copy_with(fragment=None)
    except httpx.InvalidURL:
        raise ValueError("Invalid source URL.") from None

    started = time.monotonic()
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            for redirect in range(MAX_REDIRECTS + 1):
                address = _public_address(current)
                target = current.copy_with(host=address)
                with client.stream(
                    "GET", target,
                    headers={
                        "Host": current.netloc.decode("ascii"),
                        "Accept": "text/html, application/xhtml+xml, text/markdown, text/plain",
                        "Accept-Encoding": "identity",
                    },
                    extensions={"sni_hostname": current.raw_host.decode("ascii")},
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("Location")
                        if not location or redirect == MAX_REDIRECTS:
                            raise ValueError("Source URL has an invalid or excessive redirect chain.")
                        current = current.join(location).copy_with(fragment=None)
                        continue
                    if response.status_code >= 500:
                        raise SourceFetchError("The source server is unavailable.")
                    if response.status_code != 200:
                        raise ValueError(f"Source returned HTTP {response.status_code}.")

                    media_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if media_type not in {"text/html", "application/xhtml+xml", "text/markdown", "text/plain"}:
                        raise ValueError("Source must return HTML, Markdown, or plain text.")

                    content = bytearray()
                    for chunk in response.iter_bytes():
                        if time.monotonic() - started > 20:
                            raise SourceFetchError("Source request timed out.", 504)
                        if len(content) + len(chunk) > MAX_SOURCE_BYTES:
                            raise ValueError("Source exceeds the 1 MiB download limit.")
                        content.extend(chunk)
                    try:
                        text = content.decode(response.encoding or "utf-8", errors="replace")
                    except LookupError:
                        text = content.decode("utf-8", errors="replace")

                    if media_type in {"text/html", "application/xhtml+xml"}:
                        parser = ArticleTextParser()
                        parser.feed(text)
                        parser.close()
                        text = parser.text()
                    if not text.strip():
                        raise ValueError("Source contains no readable article text.")
                    return FetchedPost(text, str(current))
    except httpx.InvalidURL:
        raise ValueError("Source contains an invalid redirect URL.") from None
    except httpx.TimeoutException:
        raise SourceFetchError("Source request timed out.", 504) from None
    except httpx.RequestError:
        raise SourceFetchError("Could not fetch the source article.") from None

    raise ValueError("Source URL has an excessive redirect chain.")
