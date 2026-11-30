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

SCHEMA_VERSION = 3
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


def _extract_query_terms(raw_query: str) -> list[str]:
    """Extract searchable ASCII/identifier/CJK tokens from a user query."""
    return re.findall(r"[A-Za-z0-9_.\-/:]+|[\u4e00-\u9fff]+", raw_query)[:12]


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
