from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pi_python import (
    Message,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
    tool,
)

from ..runtime_ext import ExtensionHealth
from ..storage.blobs import LocalBlobStore
from ..storage.sqlite import (
    FileBindingRecord,
    FtsHit,
    SQLiteSessionStore,
    TaskCheckpointRecord,
)

DEFAULT_CONTEXT_WINDOW = 32_000
DEFAULT_OUTPUT_RESERVE = 4_000
DEFAULT_SAFETY_MARGIN = 1_000
MAX_MEMORY_MD_CHARS = 4_000
MAX_FILE_PREVIEW_CHARS = 240
MAX_RECALL_HITS = 5


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, round(len(text) / 3.5))


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, TextContent):
                parts.append(block.text)
            elif hasattr(block, "text") and isinstance(block.text, str):
                parts.append(block.text)
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p).strip()
    return str(content or "").strip()


def _estimate_message_tokens(msg: Message) -> int:
    return estimate_text_tokens(_message_text(msg)) + 8


def _group_atomic_turns(messages: list[Message]) -> list[list[Message]]:
    """Group messages so Assistant tool_calls and their following ToolResultMessages stay atomic."""
    groups: list[list[Message]] = []
    idx = 0
    n = len(messages)
    while idx < n:
        msg = messages[idx]
        group = [msg]
        idx += 1
        while idx < n and isinstance(messages[idx], ToolResultMessage):
            group.append(messages[idx])
            idx += 1
        groups.append(group)
    return groups


class MemoryPreferencesStore:
    """Manages ~/.personal-agent/MEMORY.md permanent user preferences with strict size bounding."""

    def __init__(self, path: Path, *, max_chars: int = MAX_MEMORY_MD_CHARS) -> None:
        self.path = path
        self.max_chars = max_chars

    def load_text(self) -> str:
        if not self.path.is_file():
            return ""
        raw = self.path.read_text(encoding="utf-8", errors="replace").strip()
        if len(raw) > self.max_chars:
            return raw[: self.max_chars] + "\n... [MEMORY.md truncated to budget]"
        return raw

    def add_preference(self, text: str) -> str:
        clean = " ".join(text.strip().split())
        if not clean:
            raise ValueError("Preference text cannot be empty")
        bullet = clean if clean.startswith("- ") else f"- {clean}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing_lines = (
            self.path.read_text(encoding="utf-8", errors="replace").splitlines()
            if self.path.is_file()
            else []
        )
        if bullet not in existing_lines:
            if not existing_lines:
                existing_lines = ["# User Preferences (MEMORY.md)", "", bullet]
            else:
                existing_lines.append(bullet)
            self.path.write_text("\n".join(existing_lines).rstrip() + "\n", encoding="utf-8")
        return bullet


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    estimated_tokens: int
    hard_limit: int
    soft_limit: int
    needs_compaction: bool
    omitted_count: int
    recalled_count: int
    active_file_count: int


class ContextHarness:
    """M2-A deterministic context assembly, recall, revocation, and token budget harness."""

    name: str = "context_harness"
    kind: str = "memory"

    def __init__(
        self,
        *,
        store: SQLiteSessionStore,
        blobs: LocalBlobStore,
        memory_md_path: Path,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        output_reserve: int = DEFAULT_OUTPUT_RESERVE,
        safety_margin: int = DEFAULT_SAFETY_MARGIN,
    ) -> None:
        self.store = store
        self.blobs = blobs
        self.memory = MemoryPreferencesStore(memory_md_path)
        self.context_window = context_window
        self.output_reserve = output_reserve
        self.safety_margin = safety_margin
        self.active_session_id: str = ""
        self.active_task_id: str = ""
        self.last_budget_decision: BudgetDecision | None = None
        self.last_recalled_ids: tuple[str, ...] = ()

    # --- RuntimeExtension protocol ---

    async def setup(self, _context: Any) -> None:
        self.blobs.root.mkdir(parents=True, exist_ok=True)

    def health_check(self) -> ExtensionHealth:
        try:
            ver = self.store.schema_version()
            mem_exists = self.memory.path.is_file()
            detail = f"schema_v{ver}, memory_md={'yes' if mem_exists else 'no'}"
            if self.last_budget_decision is not None:
                d = self.last_budget_decision
                detail += f", last_tokens={d.estimated_tokens}/{d.hard_limit}"
            return ExtensionHealth(self.name, "memory", ver >= 2, detail)
        except Exception as exc:
            return ExtensionHealth(self.name, "memory", False, f"{type(exc).__name__}: {exc}")

    async def aclose(self) -> None:
        return None

    # --- File Bindings & Revocation ---

    def attach_file(
        self,
        source: Path,
        *,
        session_id: str,
        task_id: str = "",
    ) -> FileBindingRecord:
        src = source.resolve()
        if not src.is_file():
            raise FileNotFoundError(f"File not found: {source}")
        stored = self.blobs.put_file(src, namespace="files")
        mime, _ = mimetypes.guess_type(src.name)
        return self.store.bind_file(
            artifact_id=stored.artifact_id,
            session_id=session_id,
            task_id=task_id,
            filename=src.name,
            sha256=stored.sha256,
            object_key=stored.object_key,
            size_bytes=stored.size_bytes,
            mime=mime or "text/plain",
        )

    def revoke_file(self, ref: str) -> FileBindingRecord:
        return self.store.revoke_file(ref)

    def list_active_files(
        self, *, session_id: str, task_id: str = ""
    ) -> list[FileBindingRecord]:
        by_id: dict[str, FileBindingRecord] = {}
        for rec in self.store.list_file_bindings(session_id=session_id, active_only=True):
            by_id[rec.id] = rec
        if task_id:
            for rec in self.store.list_file_bindings(task_id=task_id, active_only=True):
                by_id[rec.id] = rec
        return sorted(by_id.values(), key=lambda r: (r.filename, r.version))

    def read_bound_file(
        self,
        ref: str,
        *,
        max_chars: int = 8000,
        session_id: str | None = None,
    ) -> str:
        binding = self.store.get_file_binding(
            ref, session_id=session_id or self.active_session_id or None
        )
        if binding is None:
            raise FileNotFoundError(f"Attached file binding not found: {ref}")
        if binding.status == "revoked":
            raise PermissionError(
                f"Access denied: attached file '{binding.filename}' "
                f"({binding.id} / {binding.artifact_id}) has been revoked."
            )
        content = self.blobs.get_text(
            binding.object_key,
            expected_sha256=binding.sha256,
            max_chars=max_chars,
        )
        return (
            f"# Attached File: {binding.filename} (v{binding.version}, "
            f"binding={binding.id}, artifact={binding.artifact_id})\n{content}"
        )

    # --- Deterministic Context Assembly ---

    def recall_for_query(
        self,
        query: str,
        *,
        exclude_message_ids: set[str] | frozenset[str] = frozenset(),
        limit: int = MAX_RECALL_HITS,
    ) -> list[FtsHit]:
        return self.store.search_ledger_fts(
            query,
            exclude_message_ids=exclude_message_ids,
            limit=limit,
        )

    def build_context(
        self,
        messages: list[Message],
        *,
        base_system_prompt: str,
        session_id: str,
        task_id: str = "",
        current_window_message_ids: set[str] | frozenset[str] = frozenset(),
    ) -> list[Message]:
        history = [m for m in messages if not isinstance(m, SystemMessage)]
        sections: list[str] = [base_system_prompt.strip()]

        # 1. Permanent preferences (MEMORY.md)
        memory_text = self.memory.load_text()
        if memory_text:
            sections.append(f"## Permanent User Preferences (MEMORY.md)\n{memory_text}")

        # 2. Active task checkpoint (filtering out items whose only evidence is a revoked artifact)
        checkpoint: TaskCheckpointRecord | None = None
        if task_id:
            checkpoint = self.store.get_latest_checkpoint(task_id, filter_revoked=True)
        if checkpoint is not None:
            sections.append(self._format_checkpoint(checkpoint))

        # 3. Active attached files (strictly excluding revoked bindings)
        active_files = self.list_active_files(session_id=session_id, task_id=task_id)
        if active_files:
            file_lines = ["## Active Attached Files (use read_attached_file to inspect full text)"]
            for fb in active_files:
                preview = ""
                if fb.mime.startswith("text/") or fb.filename.endswith((".md", ".json", ".yaml", ".yml", ".toml", ".py", ".txt", ".log")):
                    try:
                        raw_preview = self.blobs.get_text(
                            fb.object_key,
                            expected_sha256=fb.sha256,
                            max_chars=MAX_FILE_PREVIEW_CHARS,
                        )
                        compact = " ".join(raw_preview.split())
                        preview = f" | preview: {compact}"
                    except Exception:
                        preview = ""
                file_lines.append(
                    f"- {fb.filename} v{fb.version} (binding={fb.id}, artifact={fb.artifact_id}, {fb.size_bytes}B){preview}"
                )
            sections.append("\n".join(file_lines))

        # 4. FTS5 recall index hits (deduplicated strictly by message_id, excluding current window)
        latest_user_text = ""
        for msg in reversed(history):
            if isinstance(msg, UserMessage):
                latest_user_text = _message_text(msg)
                if latest_user_text:
                    break

        recalled_hits: list[FtsHit] = []
        if latest_user_text:
            recalled_hits = self.recall_for_query(
                latest_user_text,
                exclude_message_ids=current_window_message_ids,
                limit=MAX_RECALL_HITS,
            )
        if recalled_hits:
            recall_lines = [
                "## Ledger Recall Index (FTS5 hits outside current window; call fetch_messages(message_ids) for full text)"
            ]
            for hit in recalled_hits:
                short_prev = hit.preview[:100] + ("…" if len(hit.preview) > 100 else "")
                recall_lines.append(
                    f"- [{hit.message_id} | {hit.session_id} | {hit.role}] {short_prev}"
                )
            sections.append("\n".join(recall_lines))

        assembled_system = "\n\n".join(sections)

        # 5. Token budget gate
        hard_limit = max(2048, self.context_window - self.output_reserve - self.safety_margin)
        soft_limit = min(int(self.context_window * 0.8), hard_limit)
        system_tokens = estimate_text_tokens(assembled_system)
        groups = _group_atomic_turns(history)
        group_tokens = [sum(_estimate_message_tokens(m) for m in g) for g in groups]

        total_tokens = system_tokens + sum(group_tokens)
        omitted_count = 0
        kept_groups = list(groups)
        kept_tokens = list(group_tokens)

        while len(kept_groups) > 1 and (system_tokens + sum(kept_tokens)) > hard_limit:
            dropped = kept_groups.pop(0)
            kept_tokens.pop(0)
            omitted_count += len(dropped)

        trimmed_history = [m for g in kept_groups for m in g]
        final_tokens = system_tokens + sum(kept_tokens)
        self.last_budget_decision = BudgetDecision(
            estimated_tokens=final_tokens,
            hard_limit=hard_limit,
            soft_limit=soft_limit,
            needs_compaction=final_tokens >= soft_limit or omitted_count > 0,
            omitted_count=omitted_count,
            recalled_count=len(recalled_hits),
            active_file_count=len(active_files),
        )
        self.last_recalled_ids = tuple(h.message_id for h in recalled_hits)

        return [SystemMessage(assembled_system), *trimmed_history]

    @staticmethod
    def _format_checkpoint(cp: TaskCheckpointRecord) -> str:
        lines = [f"## Active Task Checkpoint: {cp.task_id} (v{cp.version})"]
        if cp.goal:
            lines.append(f"- Goal: {cp.goal}")
        if cp.confirmed_progress:
            lines.append("- Confirmed Progress:")
            for item in cp.confirmed_progress:
                refs = [r for r in (item.evidence_msg_id, item.artifact_id) if r]
                suffix = f" [ref: {', '.join(refs)}]" if refs else ""
                lines.append(f"  - {item.text}{suffix}")
        if cp.blockers:
            lines.append("- Blockers:")
            for item in cp.blockers:
                lines.append(f"  - {item.text}")
        if cp.next_steps:
            lines.append("- Next Steps:")
            for item in cp.next_steps:
                lines.append(f"  - {item.text}")
        return "\n".join(lines)

    # --- Recall & File Tools ---

    def create_harness_tools(self) -> list[Any]:
        harness = self

        @tool
        def search_ledger(query: str, limit: int = 5) -> str:
            """Search the SQLite FTS5 ledger for exact error codes, identifiers, or historical messages."""
            hits = harness.store.search_ledger_fts(query, limit=max(1, min(limit, 20)))
            if not hits:
                return f"No ledger messages matched query: {query}"
            lines = [f"Found {len(hits)} ledger hit(s) for '{query}':"]
            for h in hits:
                lines.append(f"- {h.message_id} ({h.session_id} #{h.seq} {h.role}): {h.preview}")
            return "\n".join(lines)

        @tool
        def fetch_messages(message_ids: list[str]) -> str:
            """Fetch full message contents from the SQLite ledger by message_id."""
            records = harness.store.get_messages_by_ids(message_ids)
            if not records:
                return "No matching ledger messages found."
            blocks: list[str] = []
            for rec in records:
                blocks.append(
                    f"=== {rec.id} | session={rec.session_id} | seq={rec.seq} | role={rec.role} ===\n"
                    f"{rec.full_text()}"
                )
            return "\n\n".join(blocks)

        @tool
        def read_attached_file(ref: str, max_chars: int = 8000) -> str:
            """Read an active attached file by binding_id, artifact_id, or filename. Revoked files are rejected."""
            return harness.read_bound_file(ref, max_chars=max(100, min(max_chars, 32_000)))

        return [search_ledger, fetch_messages, read_attached_file]
