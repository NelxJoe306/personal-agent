from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .harness import RecallHit
from .storage import (
    CheckpointItem,
    FileBindingRecord,
    FtsHit,
    MemoryReceiptRecord,
    SemanticFactRecord,
    TaskCheckpointRecord,
)


class _RuntimeMemoryAndFilesMixin:
    """Context harness facades on AgentRuntime: file bindings, memory preferences, checkpoints, ledger & recall."""

    cwd: Path
    session: Any
    store: Any
    harness: Any
    background_queue: Any
    _prompt_running: bool
    _revocation_revision: int
    _session_persisted: bool
    _provider: Any
    _model: Any
    _thinking_level: Any
    _window_message_ids: list[str]
    _ensure_session_persisted: Any
    _build_agent: Any

    def attach_file(self, path: str | Path) -> FileBindingRecord:
        candidate = Path(path).expanduser()
        resolved = candidate.resolve() if candidate.is_absolute() else (self.cwd / candidate).resolve()
        self._ensure_session_persisted()
        return self.harness.attach_file(
            resolved,
            session_id=self.session.id,
            task_id=self.active_task_id,
        )

    def attach_bytes(
        self,
        filename: str,
        data: bytes,
        *,
        mime: str | None = None,
    ) -> FileBindingRecord:
        self._ensure_session_persisted()
        return self.harness.attach_bytes(
            filename,
            data,
            session_id=self.session.id,
            task_id=self.active_task_id,
            mime=mime,
        )

    def revoke_files(self, ref: str) -> list[FileBindingRecord]:
        revoked = self.harness.revoke_files(
            ref,
            session_id=self.session.id,
            task_id=self.active_task_id,
        )
        if not self._prompt_running:
            self._revocation_revision = self.store.revocation_revision()
            self._reload_history()
        return revoked

    def _reload_history(self) -> None:
        self.harness.reset_turn_ref_cache()
        if self._session_persisted and self._provider is not None:
            messages = self.store.load_messages(self.session.id)
            self._window_message_ids = [
                record.id for record in self.store.list_ledger_records(self.session.id, limit=100_000)
            ]
            self._build_agent(
                self._provider,
                self._model or "mock",
                thinking_level=self._thinking_level,
                messages=messages,
            )

    def revoke_file(self, ref: str) -> FileBindingRecord:
        return self.revoke_files(ref)[0]

    def list_attached_files(self, *, active_only: bool = True) -> list[FileBindingRecord]:
        if active_only:
            return self.harness.list_active_files(
                session_id=self.session.id, task_id=self.active_task_id
            )
        return self.store.list_file_bindings(session_id=self.session.id, active_only=False)

    def add_memory_preference(self, text: str) -> str:
        return self.harness.memory.add_preference(text)

    def read_memory_preferences(self) -> str:
        return self.harness.memory.load_text()

    @property
    def active_task_id(self) -> str:
        return self.harness.active_task_id

    def set_active_task(self, task_id: str) -> str:
        self.harness.active_task_id = task_id.strip()
        return self.harness.active_task_id

    def save_task_checkpoint(
        self,
        *,
        task_id: str,
        goal: str,
        confirmed_progress: Sequence[CheckpointItem] | None = (),
        blockers: Sequence[CheckpointItem] | None = (),
        next_steps: Sequence[CheckpointItem] | None = (),
    ) -> TaskCheckpointRecord:
        self._ensure_session_persisted()
        self.set_active_task(task_id)
        return self.store.save_task_checkpoint(
            task_id=task_id,
            session_id=self.session.id,
            goal=goal,
            confirmed_progress=confirmed_progress,
            blockers=blockers,
            next_steps=next_steps,
        )

    def get_active_checkpoint(self, task_id: str | None = None) -> TaskCheckpointRecord | None:
        target = (task_id if task_id is not None else self.active_task_id).strip()
        if not target:
            return None
        return self.store.get_latest_checkpoint(target, filter_revoked=True)

    def search_ledger(self, query: str, *, limit: int = 8) -> list[FtsHit]:
        return self.store.search_ledger_fts(query, limit=limit)

    def recall_three_way(self, query: str, *, limit: int = 8) -> list[RecallHit]:
        return self.harness.recall_three_way(query, limit=limit)

    def distill_pending_memory(self, *, limit: int = 32) -> list[MemoryReceiptRecord]:
        """Drain queued background distillation notices and commit pending durable memory_jobs."""
        while self.background_queue.pending_count > 0:
            batch = self.background_queue.drain_batch()
            if not batch:
                break
        return self.harness.drain_pending_memory_jobs(limit=limit)

    def list_semantic_facts(
        self, *, topic: str | None = None, active_only: bool = True, limit: int = 30
    ) -> list[SemanticFactRecord]:
        return self.store.list_semantic_facts(topic=topic, active_only=active_only, limit=limit)
