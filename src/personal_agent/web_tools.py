from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from pi_python import tool

from .permissions import PermissionGate
from .storage.blobs import LocalBlobStore

MAX_WEB_DOWNLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB hard download cap
MAX_WEB_REDIRECTS = 5
DEFAULT_WEB_FETCH_CHARS = 12_000
WEB_TIMEOUT_SECONDS = 20.0
USER_AGENT = "personal-agent/0.1 (+https://github.com/NelxJoe306/personal-agent)"

DnsResolver = Callable[[str, int], Awaitable[list[str]]]


async def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and addr not in ips:
            ips.append(addr)
    return ips


def _is_blocked_ip(raw_ip: str) -> bool:
    """Reject loopback (127.0.0.1/::1), private, link-local (169.254.169.254), multicast, reserved, or non-global IPs."""
    clean = raw_ip.split("%", 1)[0].strip()
    ip = ipaddress.ip_address(clean)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def validate_public_url(
    raw_url: str,
    *,
    dns_resolver: DnsResolver | None = None,
) -> tuple[str, str]:
    """Validate http(s) URL and resolve DNS to ensure every target IP is strictly public (SSRF protection)."""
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
        if _is_blocked_ip(host):
            raise PermissionError(f"SSRF blocked: non-public IP address '{host}' is forbidden.")
        return url, host
    except ValueError:
        pass

    resolver = dns_resolver or _default_dns_resolver
    try:
        ips = await resolver(host, port)
    except OSError as exc:
        raise ConnectionError(f"DNS lookup failed for '{host}': {exc}") from exc
    if not ips:
        raise ConnectionError(f"DNS lookup returned no addresses for '{host}'.")
    for ip_str in ips:
        if _is_blocked_ip(ip_str):
            raise PermissionError(
                f"SSRF blocked: host '{host}' resolved to non-public address '{ip_str}'."
            )
    return url, host


class _HTMLToMarkdownParser(HTMLParser):
    """Lightweight stdlib HTML -> Markdown converter that drops scripts, styles, and invisible boilerplate."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
    _BLOCK_TAGS = frozenset({"p", "div", "section", "article", "header", "footer", "tr", "blockquote", "pre"})
    _HEADING_LEVELS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_pre = False
        self._link_href: str | None = None
        self._link_buf: list[str] = []
        self._out: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_LEVELS:
            self._out.append(f"\n\n{self._HEADING_LEVELS[t]} ")
        elif t == "li":
            self._out.append("\n- ")
        elif t == "br":
            self._out.append("\n")
        elif t == "pre":
            self._in_pre = True
            self._out.append("\n```\n")
        elif t == "code" and not self._in_pre:
            self._out.append("`")
        elif t == "a":
            href = dict(attrs).get("href") or ""
            if href.startswith(("http://", "https://")):
                self._link_href = href
                self._link_buf = []
        elif t in self._BLOCK_TAGS:
            self._out.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "pre":
            self._in_pre = False
            self._out.append("\n```\n")
        elif t == "code" and not self._in_pre:
            self._out.append("`")
        elif t == "a" and self._link_href is not None:
            label = " ".join("".join(self._link_buf).split())
            href = self._link_href
            self._link_href = None
            self._link_buf = []
            if label:
                self._out.append(f"[{label}]({href})")
            else:
                self._out.append(href)
        elif t in self._HEADING_LEVELS or t in self._BLOCK_TAGS:
            self._out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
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
        raw = "".join(self._out)
        lines = [line.rstrip() for line in raw.splitlines()]
        cleaned = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def html_to_markdown(html_text: str) -> str:
    parser = _HTMLToMarkdownParser()
    parser.feed(html_text)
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
    tavily_api_key: str | None = None,
) -> list[Any]:
    """Create SSRF-safe web_fetch and Tavily-backed web_search tools."""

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
        current_url, _host = await validate_public_url(url, dns_resolver=dns_resolver)
        if permission_gate is not None:
            await permission_gate.authorize("web_fetch", "web-fetch", {"url": current_url})

        client_kwargs: dict[str, Any] = {
            "follow_redirects": False,
            "timeout": httpx.Timeout(WEB_TIMEOUT_SECONDS),
            "headers": {"User-Agent": USER_AGENT, "Accept": "text/html,text/plain,application/json,*/*;q=0.5"},
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        final_url = current_url
        content_type = ""
        body_bytes = bytearray()

        async with httpx.AsyncClient(**client_kwargs) as client:
            for hop in range(MAX_WEB_REDIRECTS + 1):
                async with client.stream("GET", final_url) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        location = resp.headers.get("location", "").strip()
                        if not location:
                            raise ValueError(f"Redirect response ({resp.status_code}) missing Location header.")
                        if hop >= MAX_WEB_REDIRECTS:
                            raise ValueError(f"Too many redirects (>{MAX_WEB_REDIRECTS}) while fetching {url}")
                        next_url = urljoin(final_url, location)
                        prev_host = (urlsplit(final_url).hostname or "").lower()
                        final_url, next_host = await validate_public_url(next_url, dns_resolver=dns_resolver)
                        # Cross-domain redirect must also be authorized by PermissionGate!
                        if permission_gate is not None and next_host != prev_host:
                            await permission_gate.authorize("web_fetch", "web-fetch", {"url": final_url})
                        continue

                    resp.raise_for_status()
                    content_type = resp.headers.get("content-type", "")
                    if not _is_supported_text_content_type(content_type):
                        raise ValueError(
                            f"Unsupported binary content-type '{content_type}' from {final_url}; web_fetch only reads text/HTML/JSON."
                        )
                    async for chunk in resp.aiter_bytes():
                        body_bytes.extend(chunk)
                        if len(body_bytes) > MAX_WEB_DOWNLOAD_BYTES:
                            break
                    break

        decoded = bytes(body_bytes[:MAX_WEB_DOWNLOAD_BYTES]).decode("utf-8", errors="replace")
        mime = content_type.split(";", 1)[0].strip().lower()
        text = html_to_markdown(decoded) if mime in {"", "text/html", "application/xhtml+xml"} else decoded.strip()

        cap = max(500, min(max_chars, 32_000))
        offset = max(0, start_index)
        total_len = len(text)
        blob_note = ""
        if blobs is not None and total_len > cap:
            stored = blobs.put_bytes(text.encode("utf-8"), namespace="web", suffix=".md")
            blob_note = f"\n[Full page cached in BlobStore: {stored.artifact_id} ({total_len} chars)]"

        sliced = text[offset : offset + cap]
        more_note = ""
        if offset + cap < total_len:
            next_idx = offset + cap
            more_note = f"\n... [truncated at {next_idx}/{total_len} chars; call web_fetch(..., start_index={next_idx}) to read more]"

        return (
            f'<untrusted_web_data url="{final_url}">\n'
            f"{sliced}{more_note}{blob_note}\n"
            f"</untrusted_web_data>"
        )

    @tool
    async def web_search(query: str, max_results: int = 5) -> str:
        """Search the public web via Tavily API (requires TAVILY_API_KEY, or configure a search MCP server in mcp.json)."""
        clean_query = query.strip()
        if not clean_query:
            raise ValueError("Search query cannot be empty.")
        if permission_gate is not None:
            await permission_gate.authorize("web_search", "web-search", {"query": clean_query})

        api_key = (tavily_api_key if tavily_api_key is not None else os.environ.get("TAVILY_API_KEY", "")).strip()
        if not api_key:
            return (
                "web_search is not configured: set TAVILY_API_KEY in your environment, "
                "or attach a search MCP server in ~/.personal-agent/mcp.json."
            )

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(WEB_TIMEOUT_SECONDS),
            "headers": {"User-Agent": USER_AGENT},
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        cap = max(1, min(max_results, 10))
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

        lines = [f'<untrusted_web_search query="{clean_query}">']
        for idx, item in enumerate(results[:cap], start=1):
            if not isinstance(item, dict):
                continue
            title = " ".join(str(item.get("title", "")).split()) or "(untitled)"
            item_url = str(item.get("url", "")).strip()
            snippet = " ".join(str(item.get("content", "")).split())[:260]
            lines.append(f"{idx}. {title}\n   URL: {item_url}\n   {snippet}")
        lines.append("</untrusted_web_search>")
        return "\n".join(lines)

    setattr(web_fetch, "permission_tier", "web-fetch")
    setattr(web_search, "permission_tier", "web-search")
    return [web_search, web_fetch]
