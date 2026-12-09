from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal

from pi_python import (
    ImageContent,
    Message,
    TextContent,
    ToolResultMessage,
    UserMessage,
)

SCHEMA_VERSION = 4
REVOKED_FILE_NOTICE = "[REDACTED: attached file source was revoked]"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _compact_images_for_ledger(messages: Sequence[Message]) -> list[Message]:
    """Strip inline base64 ImageContent payloads before persisting to SQLite so the ledger stays lean."""
    compacted: list[Message] = []
    for msg in messages:
        if isinstance(msg, (UserMessage, ToolResultMessage)) and isinstance(msg.content, list):
            if any(isinstance(block, ImageContent) for block in msg.content):
                new_blocks: list[Any] = []
                for block in msg.content:
                    if isinstance(block, ImageContent):
                        approx_kb = max(1, round(len(block.data) * 3 / 4096))
                        new_blocks.append(
                            TextContent(
                                f"[image omitted from ledger: {block.mime_type}, ~{approx_kb} KB]"
                            )
                        )
                    else:
                        new_blocks.append(block)
                compacted.append(replace(msg, content=new_blocks))
                continue
        compacted.append(msg)
    return compacted


def _extract_full_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, Sequence):
        parts: list[str] = []
        for block in content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            elif hasattr(block, "text") and isinstance(block.text, str):
                parts.append(block.text)
            elif hasattr(block, "name") and isinstance(block.name, str):
                args = getattr(block, "arguments", None)
                parts.append(f"[tool:{block.name} {args}]" if args else f"[tool:{block.name}]")
        return "\n".join(p.strip() for p in parts if p and p.strip())
    return str(content or "").strip()


def _extract_preview(message: Any, *, max_chars: int = 160) -> str:
    compact = " ".join(_extract_full_text(message).split())
    if len(compact) > max_chars:
        return compact[: max_chars - 1] + "…"
    return compact


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_STOP_SPLIT_RE = re.compile(
    r"(?:帮我|给我|发给我|告诉我|请问|麻烦|请先|一下|一下子|看看|看一下|查一下|找一下|"
    r"怎么|怎么样|如何|什么|哪些|哪个|哪几个|都有|有没有|是不是|是否|能不能|可不可以|"
    r"可以吗|为什么|为何|上次|上一次|刚才|刚刚|之前|以前|最近|现在|目前|关于|以及|"
    r"或者|还是|然后|这个|那个|这些|那些|我的|你的|我们的|你们的|没有|不是|可以|需要|"
    r"[的了呢吗吧啊呀哦哈和与及或把被我你他她它这那哪也都就还再请])+"
)
_ASCII_QUERY_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "has", "had",
        "was", "were", "are", "not", "but", "you", "your", "can", "could", "would",
        "should", "what", "which", "how", "why", "where", "when", "who", "does",
        "did", "will", "about", "into", "out", "please", "tell", "show",
        "a", "an", "as", "at", "be", "by", "do", "he", "if", "in", "is", "it",
        "me", "my", "no", "of", "on", "or", "so", "to", "up", "us", "we",
    }
)


def _extract_query_terms(raw_query: str) -> list[str]:
    """Extract searchable ASCII/identifier/CJK tokens from a user query."""
    return re.findall(r"[A-Za-z0-9_.\-/:]+|[\u4e00-\u9fff]+", raw_query)[:12]


def _extract_fts_and_short_terms(raw_query: str) -> tuple[list[str], list[str]]:
    """Split a natural Chinese/English query into FTS5 trigram terms (>=3 chars) and LIKE short terms (2 chars).

    Natural Chinese sentences are split on conversational glue and structural particles so a
    13-char Chinese question becomes content chunks + 3-grams instead of an impossible exact phrase.
    """
    fts_terms: list[str] = []
    short_terms: list[str] = []
    seen_fts: set[str] = set()
    seen_short: set[str] = set()

    def _add_fts(term: str) -> None:
        key = term.lower()
        if len(term) >= 3 and key not in seen_fts and key not in _ASCII_QUERY_STOPWORDS:
            seen_fts.add(key)
            fts_terms.append(term)

    def _add_short(term: str) -> None:
        key = term.lower()
        if len(term) == 2 and key not in seen_short and key not in _ASCII_QUERY_STOPWORDS:
            # Skip pure 2-digit numbers (e.g. "26") during normal LIKE scanning so timestamps/IDs don't flood results
            if term.isascii() and term.isdigit():
                return
            seen_short.add(key)
            short_terms.append(term)

    raw_tokens = re.findall(r"[A-Za-z0-9_.\-/:]+|[\u4e00-\u9fff]+", raw_query)
    for raw in raw_tokens[:24]:
        if _CJK_RUN_RE.fullmatch(raw):
            chunks = [c for c in _CJK_STOP_SPLIT_RE.split(raw) if len(c) >= 2]
            for chunk in chunks:
                if len(chunk) == 2:
                    _add_short(chunk)
                elif len(chunk) == 3:
                    _add_fts(chunk)
                elif len(chunk) == 4:
                    _add_fts(chunk)
                    _add_fts(chunk[:3])
                    _add_fts(chunk[1:])
                else:
                    for i in range(0, min(len(chunk) - 2, 8)):
                        _add_fts(chunk[i : i + 3])
        else:
            clean = raw.strip("._-/:")
            if len(clean) >= 3:
                _add_fts(clean)
            elif len(clean) == 2:
                _add_short(clean)

    # Fallback only when the entire query consisted of stopwords or short digits/single tokens
    if not fts_terms and not short_terms and raw_tokens:
        for raw in raw_tokens[:6]:
            clean = raw.strip("._-/:")
            if len(clean) >= 3:
                if clean.lower() not in seen_fts:
                    seen_fts.add(clean.lower())
                    fts_terms.append(clean)
            elif len(clean) >= 1:
                if clean.lower() not in seen_short:
                    seen_short.add(clean.lower())
                    short_terms.append(clean)

    return fts_terms[:16], short_terms[:8]


def _fts_trigram_expr(terms: Sequence[str]) -> str:
    """Build a safe FTS5 trigram MATCH expression for terms of length >= 3."""
    long_terms = [t for t in terms if len(t) >= 3]
    if not long_terms:
        return ""
    escaped = ['"' + t.replace('"', '""') + '"' for t in long_terms]
    return " OR ".join(escaped)


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    title: str
    cwd: str
    provider: str
    model: str
    created_at: str
    updated_at: str
    message_count: int
    profile_name: str = ""
    resolved_model: str = ""


@dataclass(frozen=True, slots=True)
class LedgerMessageRecord:
    id: str
    session_id: str
    seq: int
    role: str
    text_preview: str
    payload_json: str
    created_at: str

    def full_text(self) -> str:
        parsed = json.loads(self.payload_json)
        msg_dict = parsed.get("message")
        if isinstance(msg_dict, dict):
            content = msg_dict.get("content")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                parts: list[str] = []
                for block in content:
                    if isinstance(block, dict):
                        text = block.get("text")
                        if isinstance(text, str) and text.strip():
                            parts.append(text.strip())
                        elif isinstance(block.get("name"), str):
                            args = block.get("arguments")
                            parts.append(
                                f"[tool:{block['name']} {args}]" if args else f"[tool:{block['name']}]"
                            )
                    elif isinstance(block, str) and block.strip():
                        parts.append(block.strip())
                return "\n".join(parts).strip()
        return self.text_preview


@dataclass(frozen=True, slots=True)
class FtsHit:
    message_id: str
    session_id: str
    seq: int
    role: str
    preview: str
    score: float
    created_at: str


@dataclass(frozen=True, slots=True)
class CheckpointItem:
    text: str
    evidence_msg_id: str = ""
    artifact_id: str = ""
    source_binding_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskCheckpointRecord:
    id: str
    task_id: str
    session_id: str
    version: int
    goal: str
    confirmed_progress: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    blockers: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    next_steps: tuple[CheckpointItem, ...] = field(default_factory=tuple)
    status: Literal["active", "superseded"] = "active"
    created_at: str = ""
    source_binding_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CompactionRecord:
    id: str
    session_id: str
    summary: str
    covered_message_ids: tuple[str, ...]
    summarized_message_ids: tuple[str, ...]
    omitted_message_ids: tuple[str, ...]
    tokens_before: int
    tokens_after: int
    created_at: str


@dataclass(frozen=True, slots=True)
class FileBindingRecord:
    id: str
    artifact_id: str
    session_id: str
    task_id: str
    filename: str
    version: int
    mime: str
    size_bytes: int
    sha256: str
    object_key: str
    status: Literal["active", "revoked"]
    created_at: str
    revoked_at: str = ""


@dataclass(frozen=True, slots=True)
class ToolAuditRecord:
    id: str
    session_id: str
    tool_name: str
    args_preview: str
    decision: str
    mode: str
    created_at: str


@dataclass(frozen=True, slots=True)
class SemanticFactRecord:
    id: str
    topic: str
    fact_text: str
    workspace: str
    source_msg_id: str
    source_binding_ids: tuple[str, ...]
    status: Literal["active", "revoked", "superseded"]
    created_at: str


@dataclass(frozen=True, slots=True)
class MemoryJobRecord:
    id: str
    session_id: str
    message_ids: tuple[str, ...]
    status: Literal["pending", "done", "failed"]
    attempts: int
    error: str
    created_at: str


@dataclass(frozen=True, slots=True)
class MemoryReceiptRecord:
    job_id: str
    session_id: str
    processed_msg_ids: tuple[str, ...]
    facts_committed: int
    committed_at: str
