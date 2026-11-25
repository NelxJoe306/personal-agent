from __future__ import annotations

import asyncio
import codecs
import html
import ipaddress
import os
import re
import socket
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx
from pi_python import tool

from .permissions import PermissionGate
from .storage.blobs import LocalBlobStore

MAX_WEB_DOWNLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB hard download cap
MAX_WEB_REDIRECTS = 5
DEFAULT_WEB_FETCH_CHARS = 12_000
WEB_TIMEOUT_SECONDS = 20.0
WEB_TOTAL_TIMEOUT_SECONDS = 30.0
USER_AGENT = "personal-agent/0.1 (+https://github.com/NelxJoe306/personal-agent)"

_CLASH_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_CHARSET_HEADER_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)['\"]?", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta\b[^>]{0,256}\bcharset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)

DnsResolver = Callable[[str, int], Awaitable[list[str]]]


@dataclass(frozen=True, slots=True)
class ValidatedUrl:
    url: str
    host: str
    port: int
    ips: tuple[str, ...]


def _env_allow_fake_ip() -> bool:
    return os.environ.get("PERSONAL_AGENT_ALLOW_FAKE_IP", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and addr not in ips:
            ips.append(addr)
    return ips


def _normalize_ip(raw_ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    clean = raw_ip.split("%", 1)[0].strip()
    ip = ipaddress.ip_address(clean)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_clash_fake_ip(raw_ip: str) -> bool:
    ip = _normalize_ip(raw_ip)
    return isinstance(ip, ipaddress.IPv4Address) and ip in _CLASH_FAKE_IP_NET


def _is_blocked_ip(raw_ip: str, *, allow_fake_ip: bool = False) -> bool:
    """Reject loopback (127.0.0.1/::1), private, link-local (169.254.169.254), multicast, reserved, or non-global IPs."""
    ip = _normalize_ip(raw_ip)
    if allow_fake_ip and isinstance(ip, ipaddress.IPv4Address) and ip in _CLASH_FAKE_IP_NET:
        return False
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _reject_ip_error(host: str, ip_str: str) -> PermissionError:
    if _is_clash_fake_ip(ip_str):
        return PermissionError(
            f"SSRF blocked: host '{host}' resolved to '{ip_str}' (198.18.0.0/15, typically Clash/Mihomo fake-ip mode). "
            "Switch proxy to redir-host, or opt in explicitly with PERSONAL_AGENT_ALLOW_FAKE_IP=1."
        )
    return PermissionError(
        f"SSRF blocked: host '{host}' resolved to non-public address '{ip_str}'."
    )


async def validate_public_url(
    raw_url: str,
    *,
    dns_resolver: DnsResolver | None = None,
    allow_fake_ip: bool | None = None,
) -> ValidatedUrl:
    """Validate http(s) URL and resolve DNS to ensure every target IP is strictly public (SSRF protection)."""
    effective_fake_ip = _env_allow_fake_ip() if allow_fake_ip is None else allow_fake_ip
    url = raw_url.strip()
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'; only http and https are allowed.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing embedded credentials are not allowed.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError(f"URL is missing a hostname: {raw_url}")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local") or host.endswith(".internal"):
        raise PermissionError(f"SSRF blocked: local/internal host '{host}' is forbidden.")
    port = parsed.port or (443 if scheme == "https" else 80)

    # Check literal IP first without DNS
    try:
        ip_obj = _normalize_ip(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_blocked_ip(host, allow_fake_ip=effective_fake_ip):
            raise _reject_ip_error(host, str(ip_obj))
        return ValidatedUrl(url=url, host=host, port=port, ips=(str(ip_obj),))

    resolver = dns_resolver or _default_dns_resolver
    try:
        ips = await resolver(host, port)
    except OSError as exc:
        raise ConnectionError(f"DNS lookup failed for '{host}': {exc}") from exc
    if not ips:
        raise ConnectionError(f"DNS lookup returned no addresses for '{host}'.")

    validated_ips: list[str] = []
    for ip_str in ips:
        if _is_blocked_ip(ip_str, allow_fake_ip=effective_fake_ip):
            raise _reject_ip_error(host, ip_str)
        norm = str(_normalize_ip(ip_str))
        if norm not in validated_ips:
            validated_ips.append(norm)
    return ValidatedUrl(url=url, host=host, port=port, ips=tuple(validated_ips))


class _PinnedDnsBackend(httpcore.AsyncNetworkBackend):
    """Fail-closed network backend that connects ONLY to pre-validated pinned IP addresses (blocks DNS rebinding)."""

    def __init__(self, *, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._pinned: dict[tuple[str, int], tuple[str, ...]] = {}

    def set_pin(self, host: str, port: int, ips: Sequence[str]) -> None:
        self._pinned.clear()
        self._pinned[(host.lower().rstrip("."), port)] = tuple(ips)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        key = (host.lower().rstrip("."), port)
        pinned_ips = self._pinned.get(key)
        if not pinned_ips:
            raise PermissionError(f"SSRF blocked: unpinned outbound connection to '{host}:{port}'.")
        last_exc: Exception | None = None
        for ip in pinned_ips:
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise PermissionError("SSRF blocked: Unix domain sockets are forbidden in web_fetch.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """httpx AsyncHTTPTransport backed by a pinned-IP httpcore pool (no proxy env, no cross-hop keepalive)."""

    def __init__(self, backend: _PinnedDnsBackend) -> None:
        super().__init__(
            verify=True,
            trust_env=False,
            http1=True,
            http2=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=0),
        )
        ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=4,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            network_backend=backend,
        )


def _neutralize_envelope_tags(tag: str, content: str) -> str:
    """Prevent untrusted data from injecting a closing/opening envelope tag to escape prompt-injection isolation."""
    pattern = re.compile(rf"<(/?\s*{re.escape(tag)}\b)", re.IGNORECASE)
    return pattern.sub(r"&lt;\1", content)


def wrap_untrusted_envelope(tag: str, content: str, **attrs: str) -> str:
    attr_str = "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in attrs.items())
    safe_content = _neutralize_envelope_tags(tag, content)
    return f"<{tag}{attr_str}>\n{safe_content}\n</{tag}>"


def _normalize_charset(raw_charset: str) -> str | None:
    clean = raw_charset.strip().strip("'\"").lower()
    if not clean:
        return None
    if clean in {"gb2312", "gbk", "gb_2312-80", "cp936", "ms936"}:
        return "gb18030"
    try:
        return codecs.lookup(clean).name
    except LookupError:
        return None


def decode_web_bytes(raw: bytes, content_type: str = "") -> str:
    """Decode HTTP response bytes using header charset, HTML meta charset, UTF-8, or GB18030 fallback."""
    header_match = _CHARSET_HEADER_RE.search(content_type)
    if header_match:
        codec = _normalize_charset(header_match.group(1))
        if codec:
            return raw.decode(codec, errors="replace")

    meta_match = _META_CHARSET_RE.search(raw[:4096])
    if meta_match:
        codec = _normalize_charset(meta_match.group(1).decode("ascii", errors="ignore"))
        if codec:
            return raw.decode(codec, errors="replace")

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


class _HTMLToMarkdownParser(HTMLParser):
    """Lightweight stdlib HTML -> Markdown converter that drops scripts/styles without swallowing body text."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "title"})
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "header", "footer", "tr", "blockquote", "pre"})
    _HEADING_LEVELS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._in_pre = False
        self._link_href: str | None = None
        self._link_buf: list[str] = []
        self._out: list[str] = []

    def _flush_link(self) -> None:
        if self._link_href is None:
            return
        label = " ".join("".join(self._link_buf).split())
        href = self._link_href
        self._link_href = None
        self._link_buf = []
        if label:
            self._out.append(f"[{label}]({href})")
        else:
            self._out.append(href)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        t = tag.lower()
        if self._skip_stack:
            return
        if t == "br":
            self._out.append("\n")
        # Self-closing tags like <svg/> or <iframe/> must never push onto _skip_stack.

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_stack.append(t)
            return
        if self._skip_stack:
            return
        if t in self._HEADING_LEVELS:
            self._flush_link()
            self._out.append(f"\n\n{self._HEADING_LEVELS[t]} ")
        elif t == "li":
            self._flush_link()
            self._out.append("\n- ")
        elif t == "br":
            self._out.append("\n")
        elif t == "pre":
            self._flush_link()
            self._in_pre = True
            self._out.append("\n```\n")
        elif t == "code" and not self._in_pre:
            self._out.append("`")
        elif t == "a":
            self._flush_link()
            href = dict(attrs).get("href") or ""
            if href.startswith(("http://", "https://")):
                self._link_href = href
                self._link_buf = []
        elif t in self._BLOCK_TAGS:
            self._flush_link()
            self._out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in self._skip_stack:
                while self._skip_stack:
                    popped = self._skip_stack.pop()
                    if popped == t:
                        break
            return
        if t == "pre":
            self._in_pre = False
            self._out.append("\n```\n")
        elif t == "code" and not self._in_pre:
            self._out.append("`")
        elif t == "a":
            self._flush_link()
        elif t in self._HEADING_LEVELS or t in self._BLOCK_TAGS:
            self._flush_link()
            self._out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not data:
            return
        if self._link_href is not None:
            self._link_buf.append(data)
            return
        if self._in_pre:
            self._out.append(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            self._out.append(collapsed)

    def get_markdown(self) -> str:
        self._flush_link()
        raw = "".join(self._out)
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


_PAIRED_IFRAME_RE = re.compile(r"<iframe\b[^>]*>.*?</iframe>", re.IGNORECASE | re.DOTALL)
_STRAY_IFRAME_RE = re.compile(r"</?iframe\b[^>]*>", re.IGNORECASE)


def html_to_markdown(html_text: str) -> str:
    cleaned = _STRAY_IFRAME_RE.sub("", _PAIRED_IFRAME_RE.sub("", html_text))
    parser = _HTMLToMarkdownParser()
    parser.feed(cleaned)
    parser.close()
    return parser.get_markdown()


def _is_supported_text_content_type(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    if not mime:
        return True
    if mime.startswith("text/"):
        return True
    return mime in {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/javascript",
        "application/x-yaml",
        "application/yaml",
    }


def create_web_tools(
    *,
    permission_gate: PermissionGate | None = None,
    blobs: LocalBlobStore | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    tavily_api_key: str | None = None,
    allow_fake_ip: bool | None = None,
    total_timeout_seconds: float = WEB_TOTAL_TIMEOUT_SECONDS,
) -> list[Any]:
    """Create SSRF-safe (DNS-pinned, no-proxy, total-timeout) web_fetch and Tavily-backed web_search tools."""

    # Bounded per-session pagination cache: url -> (monotonic_ts, final_url, markdown_text, blob_artifact_id)
    _page_cache: dict[str, tuple[float, str, str, str | None]] = {}
    _PAGE_CACHE_TTL_SECONDS = 300.0
    _PAGE_CACHE_MAX_ENTRIES = 16

    @tool
    async def web_fetch(
        url: str,
        max_chars: int = DEFAULT_WEB_FETCH_CHARS,
        start_index: int = 0,
    ) -> str:
        """Fetch a public web page (http/https), convert HTML to Markdown, and return untrusted web data.

        Args:
            url: Public HTTP or HTTPS URL to fetch.
            max_chars: Maximum characters to return in this slice (default 12000).
            start_index: Character offset for reading subsequent slices of long pages.
        """
        validated = await validate_public_url(
            url, dns_resolver=dns_resolver, allow_fake_ip=allow_fake_ip
        )
        if permission_gate is not None:
            await permission_gate.authorize("web_fetch", "web-fetch", {"url": validated.url})

        cap = max(500, min(max_chars, 32_000))
        offset = max(0, start_index)

        cached = _page_cache.get(validated.url) if offset > 0 else None
        if cached is not None and (time.monotonic() - cached[0]) <= _PAGE_CACHE_TTL_SECONDS:
            _ts, final_url, text, cached_blob_id = cached
        else:
            pinned_backend = _PinnedDnsBackend(inner=network_backend)
            pinned_backend.set_pin(validated.host, validated.port, validated.ips)

            active_transport: httpx.AsyncBaseTransport = (
                transport if transport is not None else _PinnedAsyncHTTPTransport(pinned_backend)
            )

            final_url = validated.url
            content_type = ""
            body_bytes = bytearray()

            async with asyncio.timeout(total_timeout_seconds):
                async with httpx.AsyncClient(
                    transport=active_transport,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(WEB_TIMEOUT_SECONDS),
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html,text/plain,application/json,*/*;q=0.5",
                    },
                ) as client:
                    for hop in range(MAX_WEB_REDIRECTS + 1):
                        async with client.stream("GET", final_url) as resp:
                            if resp.status_code in {301, 302, 303, 307, 308}:
                                location = resp.headers.get("location", "").strip()
                                if not location:
                                    raise ValueError(
                                        f"Redirect response ({resp.status_code}) missing Location header."
                                    )
                                if hop >= MAX_WEB_REDIRECTS:
                                    raise ValueError(
                                        f"Too many redirects (>{MAX_WEB_REDIRECTS}) while fetching {url}"
                                    )
                                next_url = urljoin(final_url, location)
                                prev_parts = urlsplit(final_url)
                                next_parts = urlsplit(next_url)
                                prev_host = (prev_parts.hostname or "").lower().rstrip(".")
                                next_validated = await validate_public_url(
                                    next_url,
                                    dns_resolver=dns_resolver,
                                    allow_fake_ip=allow_fake_ip,
                                )
                                if prev_parts.scheme.lower() == "https" and next_parts.scheme.lower() == "http":
                                    raise PermissionError(
                                        f"Refused insecure redirect downgrade from https to http: {final_url} -> {next_url}"
                                    )
                                if permission_gate is not None and next_validated.host != prev_host:
                                    await permission_gate.authorize(
                                        "web_fetch", "web-fetch", {"url": next_validated.url}
                                    )
                                pinned_backend.set_pin(
                                    next_validated.host, next_validated.port, next_validated.ips
                                )
                                final_url = next_validated.url
                                continue

                            resp.raise_for_status()
                            content_type = resp.headers.get("content-type", "")
                            if not _is_supported_text_content_type(content_type):
                                raise ValueError(
                                    f"Unsupported binary content-type '{content_type}' from {final_url}; "
                                    "web_fetch only reads text/HTML/JSON."
                                )
                            async for chunk in resp.aiter_bytes():
                                body_bytes.extend(chunk)
                                if len(body_bytes) > MAX_WEB_DOWNLOAD_BYTES:
                                    break
                            break

            decoded = decode_web_bytes(bytes(body_bytes[:MAX_WEB_DOWNLOAD_BYTES]), content_type)
            mime = content_type.split(";", 1)[0].strip().lower()
            text = (
                html_to_markdown(decoded)
                if mime in {"", "text/html", "application/xhtml+xml"}
                else decoded.strip()
            )
            cached_blob_id = None
            if blobs is not None and len(text) > cap:
                stored = blobs.put_bytes(text.encode("utf-8"), namespace="web", suffix=".md")
                cached_blob_id = stored.artifact_id

            if len(_page_cache) >= _PAGE_CACHE_MAX_ENTRIES:
                oldest_key = min(_page_cache, key=lambda k: _page_cache[k][0])
                _page_cache.pop(oldest_key, None)
            _page_cache[validated.url] = (time.monotonic(), final_url, text, cached_blob_id)

        total_len = len(text)
        blob_note = (
            f"\n[Full page cached in BlobStore: {cached_blob_id} ({total_len} chars)]"
            if cached_blob_id and total_len > cap
            else ""
        )

        sliced = text[offset : offset + cap]
        more_note = ""
        if offset + cap < total_len:
            next_idx = offset + cap
            more_note = (
                f"\n... [truncated at {next_idx}/{total_len} chars; "
                f"call web_fetch(..., start_index={next_idx}) to read more]"
            )

        return wrap_untrusted_envelope(
            "untrusted_web_data",
            f"{sliced}{more_note}{blob_note}",
            url=final_url,
        )

    @tool
    async def web_search(query: str, max_results: int = 5) -> str:
        """Search the public web via Tavily API (requires TAVILY_API_KEY, or configure a search MCP server in mcp.json)."""
        clean_query = query.strip()
        if not clean_query:
            raise ValueError("Search query cannot be empty.")
        if permission_gate is not None:
            await permission_gate.authorize("web_search", "web-search", {"query": clean_query})

        api_key = (
            tavily_api_key if tavily_api_key is not None else os.environ.get("TAVILY_API_KEY", "")
        ).strip()
        if not api_key:
            return (
                "web_search is not configured: set TAVILY_API_KEY in your environment, "
                "or attach a search MCP server in ~/.personal-agent/mcp.json."
            )

        client_kwargs: dict[str, Any] = {
            "trust_env": False,
            "timeout": httpx.Timeout(WEB_TIMEOUT_SECONDS),
            "headers": {"User-Agent": USER_AGENT},
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        cap = max(1, min(max_results, 10))
        async with asyncio.timeout(total_timeout_seconds):
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": api_key,
                        "query": clean_query,
                        "max_results": cap,
                        "include_answer": False,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()

        results = payload.get("results") if isinstance(payload, dict) else []
        if not isinstance(results, list) or not results:
            return f"No web results found for query: {clean_query}"

        lines: list[str] = []
        for idx, item in enumerate(results[:cap], start=1):
            if not isinstance(item, dict):
                continue
            title = " ".join(str(item.get("title", "")).split()) or "(untitled)"
            item_url = str(item.get("url", "")).strip()
            snippet = " ".join(str(item.get("content", "")).split())[:260]
            lines.append(f"{idx}. {title}\n   URL: {item_url}\n   {snippet}")
        return wrap_untrusted_envelope(
            "untrusted_web_search",
            "\n".join(lines),
            query=clean_query,
        )

    setattr(web_fetch, "permission_tier", "web-fetch")
    setattr(web_search, "permission_tier", "web-search")
    return [web_search, web_fetch]
