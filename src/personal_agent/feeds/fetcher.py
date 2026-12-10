from __future__ import annotations

import asyncio
import hashlib
import html
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from ..web_tools import (
    USER_AGENT,
    DnsResolver,
    _PinnedAsyncHTTPTransport,
    _PinnedDnsBackend,
    decode_web_bytes,
    validate_public_url,
)
from .models import CandidateFeedItem, FeedItemRecord, FeedsConfig, FeedSourceConfig
from .store import FeedsStore

MAX_FEED_DOWNLOAD_BYTES = 1 * 1024 * 1024  # 1 MiB cap per feed
FEED_REQUEST_TIMEOUT_SECONDS = 15.0
FEED_TOTAL_TIMEOUT_SECONDS = 20.0
MAX_FEED_REDIRECTS = 4
MAX_CONCURRENT_FEEDS = 4

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_XML_UNSAFE_DTD_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _strip_html_snippet(raw: str, *, max_chars: int = 280) -> str:
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    plain = _HTML_TAG_RE.sub(" ", unescaped)
    compact = " ".join(plain.split()).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in wanted:
            txt = "".join(child.itertext()).strip()
            if txt:
                return txt
    return ""


def _atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_tag(child.tag) != "link":
            continue
        href = str(child.attrib.get("href") or "").strip()
        rel = str(child.attrib.get("rel") or "alternate").strip().lower()
        if not href:
            href = (child.text or "").strip()
        if not href:
            continue
        if rel == "alternate":
            return href
        if not fallback:
            fallback = href
    return fallback


def _stable_hash(unique_key: str) -> str:
    return hashlib.sha256(unique_key.encode("utf-8", errors="replace")).hexdigest()[:24]


def _safe_link(raw: str) -> str:
    clean = raw.strip()
    if clean.startswith(("http://", "https://")):
        return clean[:1024]
    return ""


def parse_rss_or_atom(raw_bytes: bytes, *, max_items: int = 10) -> list[CandidateFeedItem]:
    """Parse RSS 2.0 or Atom 1.0 bytes safely (rejecting XML DTD/ENTITY expansion)."""
    if not raw_bytes:
        return []
    if _XML_UNSAFE_DTD_RE.search(raw_bytes):
        raise ValueError("Rejected XML feed containing DOCTYPE or ENTITY declarations.")
    text = decode_web_bytes(raw_bytes, "application/xml").lstrip("\ufeff \t\r\n")
    root = ET.fromstring(text)
    root_name = _local_tag(root.tag)
    items: list[CandidateFeedItem] = []

    if root_name == "feed":
        # Atom 1.0
        for entry in root:
            if _local_tag(entry.tag) != "entry":
                continue
            title = _strip_html_snippet(_child_text(entry, "title"), max_chars=200)
            link = _safe_link(_atom_link(entry))
            entry_id = _child_text(entry, "id")
            summary = _strip_html_snippet(_child_text(entry, "summary", "content"), max_chars=280)
            published = _child_text(entry, "updated", "published")[:64]
            if not title and not link:
                continue
            key = entry_id or link or f"{title}|{published}"
            items.append(
                CandidateFeedItem(
                    item_hash=_stable_hash(key),
                    title=title or link,
                    link=link,
                    summary=summary,
                    published_at=published,
                )
            )
            if len(items) >= max_items:
                break
        return items

    # RSS 2.0 or RDF/RSS 1.0
    channel = None
    for child in root:
        if _local_tag(child.tag) == "channel":
            channel = child
            break
    container = channel if channel is not None else root
    candidates = [c for c in container if _local_tag(c.tag) == "item"]
    if not candidates and channel is not None:
        # RDF/RSS 1.0 keeps <item> directly under <rdf:RDF>
        candidates = [c for c in root if _local_tag(c.tag) == "item"]

    for elem in candidates:
        title = _strip_html_snippet(_child_text(elem, "title"), max_chars=200)
        link = _safe_link(_child_text(elem, "link"))
        guid = _child_text(elem, "guid", "id")
        summary = _strip_html_snippet(_child_text(elem, "description", "encoded", "summary"), max_chars=280)
        published = _child_text(elem, "pubdate", "date", "published", "updated")[:64]
        if not title and not link:
            continue
        key = guid or link or f"{title}|{published}"
        items.append(
            CandidateFeedItem(
                item_hash=_stable_hash(key),
                title=title or link,
                link=link,
                summary=summary,
                published_at=published,
            )
        )
        if len(items) >= max_items:
            break
    return items


def parse_json_feed(raw_bytes: bytes, *, max_items: int = 10) -> list[CandidateFeedItem]:
    """Parse JSON Feed v1/v1.1 or GitHub Releases JSON array."""
    if not raw_bytes:
        return []
    parsed = json.loads(decode_web_bytes(raw_bytes, "application/json"))
    raw_items: list[dict] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        raw_items = [x for x in parsed["items"] if isinstance(x, dict)]
    elif isinstance(parsed, list):
        raw_items = [x for x in parsed if isinstance(x, dict)]
    else:
        raise ValueError("JSON feed must be an object with 'items' list or a JSON list.")

    items: list[CandidateFeedItem] = []
    for entry in raw_items:
        title = _strip_html_snippet(
            str(entry.get("title") or entry.get("name") or entry.get("tag_name") or ""),
            max_chars=200,
        )
        link = _safe_link(str(entry.get("url") or entry.get("html_url") or entry.get("external_url") or ""))
        item_id = str(entry.get("id") or entry.get("tag_name") or "").strip()
        summary = _strip_html_snippet(
            str(entry.get("summary") or entry.get("content_text") or entry.get("content_html") or entry.get("body") or ""),
            max_chars=280,
        )
        published = str(
            entry.get("date_published") or entry.get("published_at") or entry.get("date_modified") or ""
        ).strip()[:64]
        if not title and not link:
            continue
        key = item_id or link or f"{title}|{published}"
        items.append(
            CandidateFeedItem(
                item_hash=_stable_hash(key),
                title=title or link,
                link=link,
                summary=summary,
                published_at=published,
            )
        )
        if len(items) >= max_items:
            break
    return items


@dataclass(frozen=True, slots=True)
class FetchFeedResponse:
    not_modified: bool
    raw_bytes: bytes = b""
    content_type: str = ""
    etag: str = ""
    last_modified: str = ""


async def fetch_feed_bytes(
    url: str,
    *,
    etag: str = "",
    last_modified: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    allow_fake_ip: bool | None = None,
) -> FetchFeedResponse:
    """SSRF-safe, DNS-pinned, size-bounded conditional GET for Tier 1 feeds."""
    validated = await validate_public_url(url, dns_resolver=dns_resolver, allow_fake_ip=allow_fake_ip)
    pinned_backend = _PinnedDnsBackend(inner=network_backend)
    pinned_backend.set_pin(validated.host, validated.port, validated.ips)
    active_transport: httpx.AsyncBaseTransport = (
        transport if transport is not None else _PinnedAsyncHTTPTransport(pinned_backend)
    )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/atom+xml, application/rss+xml, application/feed+json, application/xml, application/json, text/xml;q=0.8, */*;q=0.5",
    }
    if etag.strip():
        headers["If-None-Match"] = etag.strip()
    if last_modified.strip():
        headers["If-Modified-Since"] = last_modified.strip()

    final_url = validated.url
    remaining = FEED_TOTAL_TIMEOUT_SECONDS
    async with httpx.AsyncClient(
        transport=active_transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(FEED_REQUEST_TIMEOUT_SECONDS),
        headers=headers,
    ) as client:
        for hop in range(MAX_FEED_REDIRECTS + 1):
            hop_started = time.monotonic()
            pending_redirect: tuple[str, object] | None = None
            async with asyncio.timeout(max(0.2, remaining)):
                async with client.stream("GET", final_url) as resp:
                    if resp.status_code == 304:
                        return FetchFeedResponse(
                            not_modified=True,
                            etag=resp.headers.get("etag", etag),
                            last_modified=resp.headers.get("last-modified", last_modified),
                        )
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("location", "").strip()
                        if not loc or hop >= MAX_FEED_REDIRECTS:
                            raise ValueError(f"Feed redirect error ({resp.status_code}) for {final_url}")
                        next_url = urljoin(final_url, loc)
                        next_val = await validate_public_url(
                            next_url, dns_resolver=dns_resolver, allow_fake_ip=allow_fake_ip
                        )
                        if (
                            urlsplit(final_url).scheme.lower() == "https"
                            and urlsplit(next_val.url).scheme.lower() == "http"
                        ):
                            raise PermissionError(
                                f"Refused insecure redirect downgrade from https to http: {final_url} -> {next_val.url}"
                            )
                        pending_redirect = (next_val.url, next_val)
                    else:
                        if resp.status_code >= 400:
                            raise ValueError(f"HTTP {resp.status_code} fetching feed {final_url}")
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > MAX_FEED_DOWNLOAD_BYTES:
                                raise ValueError(
                                    f"Feed exceeds maximum size ({MAX_FEED_DOWNLOAD_BYTES} bytes): {final_url}"
                                )
                        return FetchFeedResponse(
                            not_modified=False,
                            raw_bytes=bytes(buf),
                            content_type=resp.headers.get("content-type", ""),
                            etag=resp.headers.get("etag", ""),
                            last_modified=resp.headers.get("last-modified", ""),
                        )
            remaining -= time.monotonic() - hop_started
            if pending_redirect is not None:
                final_url = pending_redirect[0]
                nv = pending_redirect[1]
                pinned_backend.set_pin(nv.host, nv.port, nv.ips)  # type: ignore[attr-defined]
    raise ValueError(f"Too many redirects fetching feed {url}")


@dataclass(slots=True)
class FeedSyncSummary:
    sources_checked: int = 0
    new_items: list[FeedItemRecord] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def _parse_feed_payload(source: FeedSourceConfig, resp: FetchFeedResponse) -> list[CandidateFeedItem]:
    ct = resp.content_type.lower()
    if source.kind == "json_feed" or "json" in ct:
        return parse_json_feed(resp.raw_bytes, max_items=source.max_items)
    # Fallback: if content looks like JSON even when kind="rss", parse as JSON; otherwise RSS/Atom XML.
    head = resp.raw_bytes.lstrip()[:1]
    if head in {b"{", b"["}:
        return parse_json_feed(resp.raw_bytes, max_items=source.max_items)
    return parse_rss_or_atom(resp.raw_bytes, max_items=source.max_items)


async def sync_all_feeds(
    config: FeedsConfig,
    store: FeedsStore,
    *,
    now: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
    allow_fake_ip: bool | None = None,
) -> FeedSyncSummary:
    """Concurrently sync all enabled feed sources with per-source fault isolation and deduplication."""
    enabled = [s for s in config.sources if s.enabled]
    summary = FeedSyncSummary()
    if not enabled:
        return summary

    sem = asyncio.Semaphore(MAX_CONCURRENT_FEEDS)

    async def _sync_one(src: FeedSourceConfig) -> tuple[str, list[FeedItemRecord], str]:
        async with sem:
            state = await asyncio.to_thread(store.get_sync_state, src.id)
            try:
                resp = await fetch_feed_bytes(
                    src.url,
                    etag=state.etag if state else "",
                    last_modified=state.last_modified if state else "",
                    transport=transport,
                    dns_resolver=dns_resolver,
                    allow_fake_ip=allow_fake_ip,
                )
                if resp.not_modified:
                    await asyncio.to_thread(
                        store.record_sync_result,
                        src.id,
                        etag=resp.etag,
                        last_modified=resp.last_modified,
                        error="",
                        now=now,
                    )
                    return src.id, [], ""
                candidates = _parse_feed_payload(src, resp)
                inserted = await asyncio.to_thread(
                    store.upsert_items, src.id, src.name, candidates, now=now
                )
                await asyncio.to_thread(
                    store.record_sync_result,
                    src.id,
                    etag=resp.etag,
                    last_modified=resp.last_modified,
                    error="",
                    now=now,
                )
                return src.id, inserted, ""
            except Exception as exc:
                err_text = f"{type(exc).__name__}: {exc}"
                await asyncio.to_thread(store.record_sync_result, src.id, error=err_text, now=now)
                return src.id, [], err_text

    results = await asyncio.gather(*(_sync_one(s) for s in enabled))
    summary.sources_checked = len(enabled)
    for sid, new_items, err in results:
        if new_items:
            summary.new_items.extend(new_items)
        if err:
            summary.errors[sid] = err
    return summary
