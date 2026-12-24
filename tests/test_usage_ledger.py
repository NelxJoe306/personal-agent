from __future__ import annotations

from pathlib import Path

from personal_agent.storage.sqlite import SQLiteSessionStore


def test_usage_ledger_records_and_filters_by_role(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "usage.db", workspace=tmp_path)
    try:
        uid_r = store.record_usage(
            role="router",
            session_id="ses_1",
            ref_id="msg_1",
            title="Main chat",
            provider="deepseek",
            model="deepseek-flash",
            thinking_level="high",
            input_tokens=1200,
            cache_read_tokens=18000,
            cache_write_tokens=0,
            output_tokens=350,
            requests=1,
            tool_calls=1,
            duration_ms=2100,
            status="completed",
        )
        uid_w = store.record_usage(
            role="worker",
            session_id="ses_1",
            ref_id="wrk_abc123",
            title="Scrape AI news",
            provider="deepseek",
            model="deepseek-flash",
            input_tokens=8500,
            cache_read_tokens=42000,
            output_tokens=1900,
            requests=6,
            tool_calls=8,
            duration_ms=14500,
            status="done",
        )
        uid_b = store.record_usage(
            role="briefing",
            session_id="ses_1",
            ref_id="brf_daily_1",
            title="定时简报: AI 早报",
            provider="deepseek",
            model="deepseek-flash",
            input_tokens=3200,
            cache_read_tokens=15000,
            output_tokens=900,
            requests=4,
            tool_calls=5,
            duration_ms=9800,
            status="done",
        )
        assert uid_r.startswith("usg_")
        assert uid_w.startswith("usg_")
        assert uid_b.startswith("usg_")

        all_rows = store.list_usage_records()
        assert len(all_rows) == 3
        assert {r["role"] for r in all_rows} == {"router", "worker", "briefing"}

        worker_rows = store.list_usage_records(role="worker")
        assert len(worker_rows) == 1
        assert worker_rows[0]["ref_id"] == "wrk_abc123"
        assert worker_rows[0]["input_tokens"] == 8500
        assert worker_rows[0]["cache_read_tokens"] == 42000
        assert worker_rows[0]["output_tokens"] == 1900
        assert worker_rows[0]["requests"] == 6
    finally:
        store.close()
