"""Telemetry writer, hashing, and the dbt_understory package over its output."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pyarrow.parquet as pq

from understory.telemetry import (
    EVENTS_SCHEMA,
    GAPS_SCHEMA,
    TEXT_SCHEMA,
    AnswerLogged,
    ClarificationApplied,
    ClarificationReturned,
    GapRecord,
    QueryExecuted,
    Refused,
    TelemetryWriter,
    TextRecord,
    ToolCalled,
    user_hash,
)
from understory.tenant import LogConfig

REPO = Path(__file__).resolve().parents[1]
DBT_PROJECT = REPO / "dbt_understory"
TEXT_ONLY_COLUMNS = {"question", "sql", "draft_answer", "spec_json"}


def _config(root: Path, tenant: str = "alpenglow", enabled: bool = True) -> LogConfig:
    return LogConfig(
        events_prefix=str(root / tenant / "events"),
        text_prefix=str(root / tenant / "text"),
        gaps_prefix=str(root / tenant / "gaps"),
        user_hash_secret="test-secret",
        enabled=enabled,
    )


def _parquet_files(prefix: Path) -> list[Path]:
    return sorted(prefix.glob("dt=*/*.parquet"))


def _wait_for(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


# --------------------------------------------------------------------------- #
# hashing
# --------------------------------------------------------------------------- #


def test_user_hash_is_stable_and_secret_bound():
    a = user_hash("alice@example.com", "secret-one")
    assert a == user_hash("alice@example.com", "secret-one")
    assert len(a) == 32
    assert int(a, 16) >= 0
    assert a != user_hash("alice@example.com", "secret-two")
    assert a != user_hash("bob@example.com", "secret-one")


# --------------------------------------------------------------------------- #
# writer
# --------------------------------------------------------------------------- #


def test_writer_writes_partitioned_parquet_per_family(tmp_path: Path):
    cfg = _config(tmp_path)
    uh = user_hash("alice", cfg.user_hash_secret)
    fixed = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600, clock=lambda: fixed)

    q = QueryExecuted(
        user_hash=uh,
        session_id="s1",
        metrics=["net_revenue"],
        dimensions=["order__country"],
        sql_hash="abc123",
        spec_hash="def456",
        row_count=12,
        governed=True,
        cache_hit=False,
        truncated=False,
        latency_ms=250,
    )
    events = [
        ToolCalled(
            user_hash=uh, session_id="s1", tool="get_context", status="resolved", latency_ms=5
        ),
        q,
        ClarificationReturned(
            user_hash=uh, session_id="s1", trap_id="revenue", options=["net", "gross"]
        ),
        ClarificationApplied(user_hash=uh, session_id="s1", trap_id="revenue", choice="net"),
        Refused(user_hash=uh, session_id="s1", reason="unanswerable", phrase="profit"),
        AnswerLogged(user_hash=uh, session_id="s1", numbers_checked=3, numbers_unsourced=1),
    ]
    for ev in events:
        writer.emit(ev)
    writer.emit_text(
        TextRecord(
            event_id=q.event_id,
            question="Net revenue by country?",
            spec_json='{"metrics": ["net_revenue"]}',
            sql="select 1",
        )
    )
    assert writer.pending == (6, 1, 0)
    writer.close()
    writer.close()  # idempotent
    assert writer.pending == (0, 0, 0)

    event_files = _parquet_files(tmp_path / "alpenglow" / "events")
    text_files = _parquet_files(tmp_path / "alpenglow" / "text")
    assert len(event_files) == 1 and len(text_files) == 1
    assert event_files[0].parent.name == "dt=2026-03-04"
    assert event_files[0].name.startswith("20260304T120000000000Z-")
    assert not list((tmp_path / "alpenglow" / "events").rglob(".tmp-*"))

    ev_table = pq.read_table(event_files[0])
    assert ev_table.schema.equals(EVENTS_SCHEMA, check_metadata=False)
    assert ev_table.num_rows == 6
    assert not TEXT_ONLY_COLUMNS & set(ev_table.column_names)
    rows = ev_table.to_pylist()
    assert [r["event"] for r in rows] == [
        "tool_called",
        "query_executed",
        "clarification_returned",
        "clarification_applied",
        "refused",
        "answer_logged",
    ]
    assert all(r["tenant"] == "alpenglow" for r in rows)
    assert rows[0]["tool"] == "get_context" and rows[0]["status"] == "resolved"
    assert rows[1]["governed"] is True and rows[1]["latency_ms"] == 250
    assert rows[2]["trap_id"] == "revenue"
    assert rows[4]["reason"] == "unanswerable"
    assert '"sql_hash":"abc123"' in rows[1]["payload"]
    assert "select 1" not in "".join(r["payload"] for r in rows)

    tx_table = pq.read_table(text_files[0])
    assert tx_table.schema.equals(TEXT_SCHEMA, check_metadata=False)
    tx = tx_table.to_pylist()
    assert len(tx) == 1
    assert tx[0]["event_id"] == q.event_id
    assert tx[0]["question"] == "Net revenue by country?"
    assert tx[0]["draft_answer"] is None

    # DuckDB reads the same layout with hive partitioning.
    con = duckdb.connect()
    glob = str(tmp_path / "*" / "events" / "*" / "*.parquet")
    got = con.execute(
        f"select event, dt, json_extract_string(payload, '$.sql_hash') "
        f"from read_parquet('{glob}', hive_partitioning=true) where event = 'query_executed'"
    ).fetchall()
    assert got == [("query_executed", datetime(2026, 3, 4).date(), "abc123")]


def test_writer_writes_gaps_family_without_identity(tmp_path: Path):
    cfg = _config(tmp_path)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600)
    writer.emit_gap(
        GapRecord(
            gap_id="g1",
            kind="ungoverned_sql",
            key="main_marts.fct_orders",
            question="Return rate for promo orders?",
            reason="no promo_code dimension on orders",
            sql="select 1",
            relations=["main_marts.fct_orders"],
        )
    )
    assert writer.pending == (0, 0, 1)
    writer.close()
    [f] = _parquet_files(tmp_path / "alpenglow" / "gaps")
    table = pq.read_table(f)
    assert table.schema.equals(GAPS_SCHEMA)
    assert "user_hash" not in table.column_names and "session_id" not in table.column_names
    row = table.to_pylist()[0]
    assert row["tenant"] == "alpenglow" and row["key"] == "main_marts.fct_orders"
    assert '"relations":["main_marts.fct_orders"]' in row["payload"]
    assert not (tmp_path / "alpenglow" / "events").exists()


def test_gaps_prefix_defaults_beside_events():
    cfg = LogConfig(events_prefix="/log/t/events", text_prefix="/log/t/text")
    assert cfg.resolved_gaps_prefix() == "/log/t/gaps"
    cfg = LogConfig(events_prefix="gs://b/t/events/", text_prefix="gs://b/t/text")
    assert cfg.resolved_gaps_prefix() == "gs://b/t/gaps"
    cfg = LogConfig(events_prefix="/log/evt", text_prefix="/log/txt")
    assert cfg.resolved_gaps_prefix() == "/log/evt-gaps"


def test_disabled_writer_writes_nothing(tmp_path: Path):
    cfg = _config(tmp_path, enabled=False)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=0.01)
    writer.emit(
        ToolCalled(user_hash="u", session_id="s", tool="t", status="resolved", latency_ms=1)
    )
    writer.emit_text(TextRecord(event_id="x", question="secret"))
    writer.flush()
    writer.close()
    assert writer.pending == (0, 0, 0)
    assert not (tmp_path / "alpenglow").exists()


def test_background_flush_on_buffer_size(tmp_path: Path):
    cfg = _config(tmp_path)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600, max_buffer=2)
    try:
        writer.emit(ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=1))
        assert _parquet_files(tmp_path / "alpenglow" / "events") == []
        writer.emit(ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=2))
        assert _wait_for(lambda: len(_parquet_files(tmp_path / "alpenglow" / "events")) == 1)
    finally:
        writer.close()


def test_background_flush_on_interval(tmp_path: Path):
    cfg = _config(tmp_path)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=0.1)
    try:
        writer.emit_text(TextRecord(event_id="e1", question="q"))
        assert _wait_for(lambda: len(_parquet_files(tmp_path / "alpenglow" / "text")) == 1)
    finally:
        writer.close()


async def test_emit_from_async_code(tmp_path: Path):
    cfg = _config(tmp_path)
    with TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600) as writer:
        writer.emit(ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=1))
    assert len(_parquet_files(tmp_path / "alpenglow" / "events")) == 1


def test_write_failure_is_logged_not_raised(tmp_path: Path, caplog):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    cfg = LogConfig(
        events_prefix=str(blocker / "events"),
        text_prefix=str(blocker / "text"),
        user_hash_secret="s",
    )
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600)
    writer.emit(ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=1))
    with caplog.at_level(logging.ERROR, logger="understory.telemetry.writer"):
        writer.close()
    assert any("closing with 1 events rows unwritten" in r.getMessage() for r in caplog.records)
    assert writer.pending == (0, 0, 0)
    assert writer.dropped["events"] == 1


# --------------------------------------------------------------------------- #
# A write that fails is kept and tried again
# --------------------------------------------------------------------------- #


class _FlakySink:
    """Fails the first `failures` writes, then writes to a list."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts: list[str] = []
        self.written: list[tuple[str, int]] = []

    def write(self, relative: str, table) -> str:
        self.attempts.append(relative)
        if self.failures:
            self.failures -= 1
            raise OSError("bucket unavailable")
        self.written.append((relative, table.num_rows))
        return relative


def _event(n: int = 1) -> ToolCalled:
    return ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=n)


def _quiet_writer(tmp_path: Path, **kwargs) -> TelemetryWriter:
    """A writer whose background thread never fires, so the test drives each flush."""
    return TelemetryWriter(_config(tmp_path), "alpenglow", flush_interval_s=3600, **kwargs)


def test_a_failed_batch_is_written_once_when_the_sink_recovers(tmp_path: Path):
    writer = _quiet_writer(tmp_path)
    sink = writer._sinks["events"] = _FlakySink(failures=2)
    try:
        writer.emit(_event(1))
        writer.emit(_event(2))
        writer.flush()
        assert writer.retained == (2, 0, 0) and sink.written == []
        writer.emit(_event(3))
        writer.flush()  # the old batch fails again, the new one waits behind it
        assert writer.retained == (3, 0, 0)
        writer.flush()
        assert writer.retained == (0, 0, 0)
        assert [rows for _, rows in sink.written] == [2, 1], "oldest first, nothing merged"
        assert sink.written[0][0] == sink.attempts[0], "the retry keeps the first name"
        assert len({name for name, _ in sink.written}) == 2
        assert writer.dropped == {"events": 0, "text": 0, "gaps": 0}
    finally:
        writer.close()


def test_a_sink_that_stays_down_keeps_a_bounded_number_of_rows(tmp_path: Path, caplog):
    writer = _quiet_writer(tmp_path, max_retained=5)
    sink = writer._sinks["events"] = _FlakySink(failures=10**6)
    try:
        with caplog.at_level(logging.ERROR, logger="understory.telemetry.writer"):
            for batch in range(4):
                writer.emit(_event(batch))
                writer.emit(_event(batch))
                writer.flush()
        assert writer.retained == (4, 0, 0), "two newest batches of two rows fit in five"
        assert writer.dropped["events"] == 4
        assert any("dropping 2 events rows" in r.getMessage() for r in caplog.records)
        # One attempt per flush while the sink is down, however many batches wait.
        assert len(sink.attempts) == 4
    finally:
        writer.close()
    assert writer.dropped["events"] == 8


def test_one_family_down_does_not_hold_up_the_others(tmp_path: Path):
    writer = _quiet_writer(tmp_path)
    writer._sinks["events"] = _FlakySink(failures=10**6)
    try:
        writer.emit(_event())
        writer.emit_gap(GapRecord(gap_id="g1", kind="invalid", key="order__promo_code"))
        writer.flush()
        assert writer.retained == (1, 0, 0)
        assert len(_parquet_files(tmp_path / "alpenglow" / "gaps")) == 1
    finally:
        writer.close()


def test_a_local_retry_replaces_and_does_not_duplicate(tmp_path: Path):
    writer = _quiet_writer(tmp_path)
    real = writer._sinks["events"]

    class WritesThenRaises:
        calls = 0

        def write(self, relative: str, table) -> str:
            WritesThenRaises.calls += 1
            where = real.write(relative, table)
            if WritesThenRaises.calls == 1:
                raise TimeoutError("the write landed and the answer was lost")
            return where

    writer._sinks["events"] = WritesThenRaises()
    try:
        writer.emit(_event())
        writer.flush()
        assert writer.retained == (1, 0, 0)
        writer.flush()
        assert writer.retained == (0, 0, 0)
    finally:
        writer.close()
    files = _parquet_files(tmp_path / "alpenglow" / "events")
    assert len(files) == 1 and pq.read_table(files[0]).num_rows == 1


def test_two_flushes_at_once_write_a_batch_once(tmp_path: Path):
    writer = _quiet_writer(tmp_path)
    gate = threading.Event()

    class Slow(_FlakySink):
        def write(self, relative: str, table) -> str:
            gate.wait(timeout=5)
            return super().write(relative, table)

    sink = writer._sinks["events"] = Slow(failures=0)
    try:
        writer.emit(_event())
        threads = [threading.Thread(target=writer.flush) for _ in range(2)]
        for t in threads:
            t.start()
        gate.set()
        for t in threads:
            t.join(timeout=10)
        assert [rows for _, rows in sink.written] == [1]
    finally:
        writer.close()


def test_gcs_precondition_failure_on_retry_counts_as_written(tmp_path: Path, monkeypatch):
    calls: list[dict] = []

    class PreconditionFailed(Exception):
        code = 412

    class FakeBlob:
        def upload_from_filename(self, filename: str, **kwargs) -> None:
            calls.append(kwargs)
            raise PreconditionFailed("object exists")

    class FakeClient:
        def bucket(self, name: str):
            return types.SimpleNamespace(blob=lambda name: FakeBlob())

    fake = types.ModuleType("google.cloud.storage")
    fake.Client = FakeClient
    monkeypatch.setitem(sys.modules, "google.cloud.storage", fake)
    cfg = LogConfig(events_prefix="gs://b/e", text_prefix="gs://b/t", user_hash_secret="s")
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600)
    writer.emit(_event())
    writer.close()
    assert calls == [{"content_type": "application/octet-stream", "if_generation_match": 0}]
    assert writer.retained == (0, 0, 0) and writer.dropped["events"] == 0


def test_gcs_prefix_uploads_through_mocked_client(tmp_path: Path, monkeypatch):
    uploads: list[tuple[str, str, bytes]] = []

    class FakeBlob:
        def __init__(self, bucket: str, name: str) -> None:
            self.bucket, self.name = bucket, name

        def upload_from_filename(
            self, filename: str, content_type: str | None = None, if_generation_match=None
        ) -> None:
            assert if_generation_match == 0, "create only: a retry must not overwrite"
            uploads.append((self.bucket, self.name, Path(filename).read_bytes()))

    class FakeBucket:
        def __init__(self, name: str) -> None:
            self.name = name

        def blob(self, name: str) -> FakeBlob:
            return FakeBlob(self.name, name)

    class FakeClient:
        instances = 0

        def __init__(self) -> None:
            FakeClient.instances += 1

        def bucket(self, name: str) -> FakeBucket:
            return FakeBucket(name)

    fake = types.ModuleType("google.cloud.storage")
    fake.Client = FakeClient
    monkeypatch.setitem(sys.modules, "google.cloud.storage", fake)

    cfg = LogConfig(
        events_prefix="gs://understory-log/alpenglow/events",
        text_prefix="gs://understory-log/alpenglow/text/",
        user_hash_secret="s",
    )
    fixed = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    writer = TelemetryWriter(cfg, "alpenglow", flush_interval_s=3600, clock=lambda: fixed)
    writer.emit(ToolCalled(user_hash="u", session_id="s", tool="t", status="ok", latency_ms=1))
    writer.emit_text(TextRecord(event_id="e", question="q"))
    writer.close()

    assert len(uploads) == 2
    names = sorted(name for _, name, _ in uploads)
    assert names[0].startswith("alpenglow/events/dt=2026-03-04/20260304T120000000000Z-")
    assert names[1].startswith("alpenglow/text/dt=2026-03-04/")
    assert {b for b, _, _ in uploads} == {"understory-log"}
    for _, name, payload in uploads:
        tmp = tmp_path / Path(name).name
        tmp.write_bytes(payload)
        assert pq.read_table(tmp).num_rows == 1
    assert FakeClient.instances == 2  # one lazily built client per sink


# --------------------------------------------------------------------------- #
# dbt package
# --------------------------------------------------------------------------- #


def _synthetic_log(root: Path, tenant: str = "alpenglow") -> dict[str, int]:
    """Two users, several sessions, every event type. Returns expected counts."""
    cfg = _config(root, tenant)
    alice = user_hash("alice", cfg.user_hash_secret)
    bob = user_hash("bob", cfg.user_hash_secret)
    t0 = datetime(2026, 3, 4, 9, 0, tzinfo=UTC)
    writer = TelemetryWriter(cfg, tenant, flush_interval_s=3600, clock=lambda: t0)
    counts = {
        "questions": 0,
        "refusals": 0,
        "clarifications": 0,
        "abandoned": 0,
        "ungoverned": 0,
        "gaps": 0,
    }

    def question(uh: str, sid: str, ts: datetime, governed: bool, text: str) -> str:
        ev = QueryExecuted(
            user_hash=uh,
            session_id=sid,
            ts=ts,
            metrics=["net_revenue"],
            dimensions=["order__country"],
            sql_hash="h",
            spec_hash="s",
            row_count=5,
            governed=governed,
            latency_ms=100,
        )
        writer.emit(
            ToolCalled(
                user_hash=uh,
                session_id=sid,
                ts=ts,
                tool="query_metrics",
                status="resolved",
                latency_ms=110,
            )
        )
        writer.emit(ev)
        writer.emit_text(TextRecord(event_id=ev.event_id, ts=ts, question=text, sql="select 1"))
        counts["questions"] += 1
        counts["ungoverned"] += 0 if governed else 1
        return ev.event_id

    def refusal(uh: str, sid: str, ts: datetime, reason: str, phrase: str | None, text: str) -> str:
        ev = Refused(user_hash=uh, session_id=sid, ts=ts, reason=reason, phrase=phrase)
        writer.emit(ev)
        writer.emit_text(TextRecord(event_id=ev.event_id, ts=ts, question=text))
        counts["questions"] += 1
        counts["refusals"] += 1
        return ev.event_id

    def gap(gap_id: str, ts: datetime, **fields) -> None:
        writer.emit_gap(GapRecord(gap_id=gap_id, ts=ts, **fields))
        counts["gaps"] += 1

    # Session A (alice): clarification answered, governed question, log_answer.
    a1 = t0
    writer.emit(
        ToolCalled(
            user_hash=alice,
            session_id="a1",
            ts=a1,
            tool="get_context",
            status="resolved",
            latency_ms=3,
        )
    )
    writer.emit(
        ClarificationReturned(
            user_hash=alice,
            session_id="a1",
            ts=a1 + timedelta(seconds=5),
            trap_id="revenue",
            options=["net", "gross"],
        )
    )
    writer.emit(
        ClarificationApplied(
            user_hash=alice,
            session_id="a1",
            ts=a1 + timedelta(seconds=40),
            trap_id="revenue",
            choice="net",
        )
    )
    counts["clarifications"] += 1
    question(
        alice, "a1", a1 + timedelta(seconds=41), True, "How were sales in the West last quarter?"
    )
    writer.emit(
        AnswerLogged(
            user_hash=alice,
            session_id="a1",
            ts=a1 + timedelta(seconds=60),
            numbers_checked=2,
            disclosures_present=1,
        )
    )

    # Session B (alice, two hours later): abandoned clarification and a refusal.
    b1 = t0 + timedelta(hours=2)
    writer.emit(
        ClarificationReturned(
            user_hash=alice, session_id="a2", ts=b1, trap_id="revenue", options=["net", "gross"]
        )
    )
    counts["clarifications"] += 1
    counts["abandoned"] += 1
    gid = refusal(
        alice,
        "a2",
        b1 + timedelta(seconds=30),
        "unanswerable",
        "profit",
        "What is our profit by SKU?",
    )
    gap(
        gid,
        b1 + timedelta(seconds=30),
        kind="unanswerable",
        key="profit",
        question="What is our profit by SKU?",
        reason="COGS is only available at category grain.",
        phrase="profit",
    )

    # Session C (bob, next day): an invalid refusal, then the run_sql fallback
    # that answered it. Both are gaps; the governed question after is not.
    c1 = t0 + timedelta(days=1)
    gid = refusal(bob, "b1", c1, "invalid", None, "Return rate for promo orders?")
    gap(
        gid,
        c1,
        kind="invalid",
        key="order__promo_code",
        missing=["order__promo_code"],
        question="Return rate for promo orders?",
        reason="Dimension 'order__promo_code' is not available for return_rate.",
        nearest=["order__country"],
    )
    gid = question(bob, "b1", c1 + timedelta(seconds=20), False, "Return rate for promo orders?")
    gap(
        gid,
        c1 + timedelta(seconds=20),
        kind="ungoverned_sql",
        key="main_marts.fct_orders",
        question="Return rate for promo orders?",
        reason="no promo_code dimension on orders",
        sql="select 1",
        relations=["main_marts.fct_orders"],
    )
    question(bob, "b1", c1 + timedelta(minutes=5), True, "Net revenue by month")

    writer.close()
    counts["sessions"] = 3
    return counts


def test_dbt_build_models_the_log(tmp_path: Path):
    log_dir = tmp_path / "log"
    expected = _synthetic_log(log_dir)
    db = tmp_path / "understory.duckdb"
    env = {**os.environ, "UNDERSTORY_DBT_DB": str(db)}
    cmd = [
        "dbt",
        "build",
        "--project-dir",
        str(DBT_PROJECT),
        "--profiles-dir",
        str(DBT_PROJECT),
        "--target-path",
        str(tmp_path / "target"),
        "--log-path",
        str(tmp_path / "logs"),
        "--no-partial-parse",
        "--vars",
        f'{{"understory_log_dir": "{log_dir}"}}',
    ]
    proc = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]

    con = duckdb.connect(str(db), read_only=True)

    def one(sql: str):
        return con.execute(sql).fetchone()

    assert one("select count(*) from main.fct_questions")[0] == expected["questions"]
    assert one("select count(*) from main.fct_refusals")[0] == expected["refusals"]
    assert one("select count(*) from main.fct_questions where not governed")[0] == (
        expected["refusals"] + expected["ungoverned"]
    )
    assert one(
        "select count(*), sum(case when abandoned then 1 else 0 end) from main.fct_clarifications"
    ) == (
        expected["clarifications"],
        expected["abandoned"],
    )
    assert one("select count(*) from main.fct_sessions")[0] == expected["sessions"]
    assert one("select count(*) from main.fct_sessions where log_answer_called")[0] == 1
    sid = one("select session_id from main.fct_sessions where log_answer_called")[0]
    assert sid == "a1"

    daily = con.execute(
        "select day, questions, governed_share, clarification_rate, abandonment_rate, "
        "refusal_rate, sessions, log_answer_rate from main.mart_eval_daily order by day"
    ).fetchall()
    assert len(daily) == 2
    day1, day2 = daily
    assert day1[1] == 2 and day1[2] == 0.5 and day1[3] == 1.0 and day1[4] == 0.5
    assert day1[5] == 0.5 and day1[6] == 2 and day1[7] == 0.5
    assert day2[1] == 3 and day2[6] == 1 and day2[7] == 0.0

    # Gaps: one row each, keyed on what was missing, with the asker counted
    # from events but never named.
    assert one("select count(*) from main.fct_gaps")[0] == expected["gaps"]
    backlog = con.execute(
        "select kind, key, occurrences, users, sample_sql from main.mart_semantic_backlog "
        "order by kind, key"
    ).fetchall()
    assert ("invalid", "order__promo_code", 1, 1, None) in backlog
    assert ("unanswerable", "profit", 1, 1, None) in backlog
    assert ("ungoverned_sql", "main_marts.fct_orders", 1, 1, "select 1") in backlog
    gaps_day2 = one("select gaps, gap_rate from main.mart_eval_daily where day = date '2026-03-05'")
    assert gaps_day2[0] == 2 and abs(gaps_day2[1] - 2 / 3) < 1e-9
    gap_cols = {r[0] for r in con.execute("describe main.fct_gaps").fetchall()}
    assert "user_hash" not in gap_cols
    assert {"missing", "nearest", "relations"} <= gap_cols

    # The events-only side of the warehouse never sees text.
    cols = {r[0] for r in con.execute("describe main.fct_questions").fetchall()}
    assert not cols & TEXT_ONLY_COLUMNS
    con.close()

    # Gap promotion reads the mart the package just built.
    from understory.harness.gaps import draft_from_backlog, read_backlog
    from understory.tenant import DuckDBConfig
    from understory.warehouse.duckdb import DuckDBWarehouse

    warehouse = DuckDBWarehouse(DuckDBConfig(path=str(db)))
    try:
        rows = read_backlog(warehouse, "alpenglow", relation="main.mart_semantic_backlog")
    finally:
        warehouse.close()
    assert {(r.kind, r.key) for r in rows} >= {
        ("invalid", "order__promo_code"),
        ("unanswerable", "profit"),
        ("ungoverned_sql", "main_marts.fct_orders"),
    }
    items = {i.source: i for i in draft_from_backlog(rows)}
    sql_gap = items["gap:ungoverned_sql:main_marts.fct_orders"]
    assert sql_gap.is_open and "select 1" in sql_gap.notes
