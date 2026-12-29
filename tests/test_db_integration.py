# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_db_integration.py - Tests for the MariaDB backend on a real server.

(src/db_postgres.py has its own parallel real-database integration tier,
test_db_postgres_integration.py, against a real PostgreSQL instance.)

Every other test in test_db.py fakes out aiomysql entirely (FakeCursor
just records the SQL text handed to it -- it never actually executes
anything). That's fast and dependency-free, but it has a real blind
spot: a typo'd column name, invalid SQL syntax, or a MariaDB-version
incompatibility (window functions, the JSON_EXTRACT clause in
_EXCLUDE_VERIFYING_SQL, the REGEXP in the is_up backfill) would sail
through every fake-cursor test without a single failure, because the fake
never checks whether the SQL
it was handed is actually valid.

These tests run the real queries against a real database instead. They
are SKIPPED by default -- set DB_INTEGRATION_TEST=1 (plus the usual
DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD env vars) to opt in. CI sets
these against a disposable MariaDB container on the CI runner;
nothing here should ever need a real database for a normal local `pytest tests/` run.
"""

import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio

from src import db_mariadb as db
from src import db_support

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        os.environ.get("DB_INTEGRATION_TEST") != "1",
        reason="set DB_INTEGRATION_TEST=1 (+ DB_HOST/DB_USER/etc) to run "
               "against a real MariaDB instance",
    ),
]


@pytest_asyncio.fixture(autouse=True)
async def _real_pool():
    """A real connection pool + schema, fresh per test.

    Function-scoped (not module-scoped) deliberately -- pytest-asyncio's
    default event loop is also function-scoped, and matching them avoids
    "fixture bound to a different event loop" failures. The small extra
    per-test connect/disconnect cost doesn't matter here: this file only
    runs in CI against a disposable container, never in the normal fast
    local test run.

    Also doubles as an implicit smoke test that init_schema()'s migration
    logic (the 1060-duplicate-column handling) behaves correctly against
    a real error code across repeated runs, not just the mocked version
    in test_db.py.
    """
    await db.init_pool()
    await db.init_schema()
    yield
    await db.close_pool()


def _unique_name(label: str) -> str:
    """A fresh monitor name per test, so tests can run against a shared
    real database without cleaning up after each other or colliding."""
    return f"itest-{label}-{uuid.uuid4().hex[:8]}"


def _now_iso(minutes_offset: int = 0) -> str:
    """A real "now" (or now +/- minutes_offset) timestamp -- deliberately
    NOT a hardcoded literal. A hardcoded date would drift: a check inserted
    at a fixed past timestamp falls outside a "last 24 hours" query once the
    actual clock moves past it, failing for a reason that has nothing to do
    with the code being tested."""
    return (
        datetime.now(timezone.utc) + timedelta(minutes=minutes_offset)
    ).isoformat()


async def test_real_fk_constraint_blocks_orphan_check():
    """The actual regression this whole test tier exists to catch: a
    real IntegrityError from MariaDB's own foreign key, not FakeDB's
    hand-written mimic of one."""
    import aiomysql
    name = _unique_name("orphan")
    with pytest.raises(aiomysql.IntegrityError):
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(),
            status="up",
        )


async def test_load_state_save_state_roundtrip_real_types():
    """Verifies the row-to-dataclass mapping survives a real round trip
    through MariaDB's actual column types (DECIMAL for uptime_pct,
    DATETIME(3) for timestamps, BOOLEAN for state_changed) -- exactly
    the kind of type mismatch FakeCursor's plain Python dicts can't
    catch, since it never converts anything."""
    name = _unique_name("roundtrip")
    state = await db.load_state(name, "http")
    assert state.status == "unknown"

    state.status = "up"
    state.total_checks = 10
    state.total_up = 8
    state.total_down = 2
    state.state_changed = True
    await db.save_state(state)

    reloaded = await db.load_state(name, "http")
    assert reloaded.status == "up"
    assert reloaded.total_checks == 10
    assert reloaded.uptime_pct == 80.0
    assert isinstance(reloaded.uptime_pct, float)  # not Decimal
    assert reloaded.state_changed is True


async def test_insert_inactive_log_style_flow_against_real_fk():
    """Mirrors main.py's _insert_inactive_log() ordering directly
    against the real schema: load_state()+save_state() must create the
    monitors row before insert_check() is attempted, or this raises."""
    name = _unique_name("inactive")
    state = await db.load_state(name, "ping")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="inactive",
    )
    checks = await db.get_recent_checks(name, hours=24)
    assert len(checks) == 1
    assert checks[0]["status"] == "inactive"


async def test_transaction_commits_both_writes_together():
    """The happy path of main.py's _record_check() pairing: both writes
    inside one db.transaction() must be visible after it commits."""
    name = _unique_name("tx-commit")
    state = await db.load_state(name, "http")
    state.total_checks = 1
    state.total_up = 1
    async with db.transaction() as conn:
        await db.save_state(state, conn=conn)
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(),
            status="200", is_up=True, response_ms=5.0, conn=conn,
        )

    reloaded = await db.load_state(name, "http")
    checks = await db.get_recent_checks(name, hours=24)
    assert reloaded.total_checks == 1
    assert len(checks) == 1


async def test_transaction_rolls_back_state_write_when_insert_fails():
    """What db.transaction() exists for, against a real MariaDB.

    _record_check() bumps monitors' lifetime counters and inserts the
    checks row. Committed separately, a failed insert would leave the counter
    bump applied, with total_checks drifting above COUNT(*) and nothing in
    the app to reconcile them.

    Forces the insert to fail the way a real database does: a
    status longer than checks.status VARCHAR(20), which the database
    itself rejects.
    """
    name = _unique_name("tx-rollback")
    # Establish a monitor with its counters already in agreement.
    state = await db.load_state(name, "http")
    state.total_checks = 1
    state.total_up = 1
    async with db.transaction() as conn:
        await db.save_state(state, conn=conn)
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(),
            status="200", is_up=True, response_ms=5.0, conn=conn,
        )
    assert (await db.load_state(name, "http")).total_checks == 1

    # Now attempt a second check whose insert is guaranteed to fail.
    state = await db.load_state(name, "http")
    state.total_checks += 1
    state.total_down += 1
    with pytest.raises(Exception):
        async with db.transaction() as conn:
            await db.save_state(state, conn=conn)
            await db.insert_check(
                monitor_name=name, check_time=_now_iso(),
                status="x" * 25,  # exceeds VARCHAR(20) -- DB rejects it
                is_up=False, conn=conn,
            )

    # The counter bump must NOT have stuck: both tables still agree.
    reloaded = await db.load_state(name, "http")
    checks = await db.get_recent_checks(name, hours=24)
    assert reloaded.total_checks == 1, (
        f"state write survived a failed insert: total_checks="
        f"{reloaded.total_checks} vs COUNT(*)={len(checks)}"
    )
    assert len(checks) == 1
    assert reloaded.total_down == 0


async def test_get_hourly_bars_real_sql_syntax():
    """Exercises the real DATE_FORMAT/GROUP BY query -- validates the
    SQL is actually syntactically correct against this MariaDB version,
    which a fake cursor can never verify."""
    name = _unique_name("bars")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="up", is_up=True, response_ms=10.0,
    )
    bars = await db.get_hourly_bars(name, hours=24)
    assert len(bars) == 24
    # Assert on the ONE bucket that actually holds the seeded check, and
    # that every other bucket is empty. Asserting
    # `any(b["status"] in ("up", "nodata") for b in bars)` instead would be
    # satisfied by the 23 empty "nodata" buckets alone, so inverting
    # _IS_UP_SQL/_IS_DOWN_SQL would leave the test green.
    with_data = [b for b in bars if b["status"] != "nodata"]
    assert len(with_data) == 1, (
        f"exactly one bucket should hold the seeded check, got {with_data}"
    )
    assert with_data[0]["status"] == "up"


async def test_get_monitor_stats_real_window_functions():
    """get_monitor_stats' outage-counting query uses LAG() OVER (...) --
    a real window function. Validates it against the actual MariaDB
    version in use, not just that FakeCursor accepted the string.

    Also covers total_timeout against a real, still-*verifying* timeout
    row: a monitor times out, and the retry catches it and recovers before it
    is ever confirmed down, so it never counts toward total_down/outages
    (_EXCLUDE_VERIFYING_SQL correctly excludes it, matching what "confirmed
    down" means) -- but a raw timeout isn't itself a claim about being down,
    so it still counts in total_timeout regardless of whether retry ever
    confirms it. That's the behavior this test locks in."""
    name = _unique_name("stats")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-10),
        status="up", is_up=True, response_ms=10.0,
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-5),
        status="down", is_up=False, response_ms=None, error="refused",
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="timeout", is_up=False, response_ms=None, error="timed out",
        details={"verifying": True},
    )
    stats = await db.get_monitor_stats(name, days=365)
    assert stats["total_checks"] == 2  # the verifying timeout is excluded here
    assert stats["total_down"] == 1  # ...and here, same reason
    assert stats["total_timeout"] == 1  # but still counted here


async def test_get_monitor_stats_confirmed_retry_check_counts_toward_its_state():
    """The pre-confirmation retry attempts don't count (see the test above),
    but the retry that actually confirms the new state is a real transition
    and counts toward it -- that's details.passed=true (set only on the
    confirming retry, see _build_verification_check_details in main.py),
    distinct from a plain details.verifying=true probe that hasn't confirmed
    anything yet. _EXCLUDE_VERIFYING_SQL carves this one case back in."""
    name = _unique_name("stats")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-10),
        status="up", is_up=True, response_ms=10.0,
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-5),
        status="timeout", is_up=False, response_ms=None, error="timed out",
        details={"verifying": True},  # unconfirmed probe -- excluded
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="down", is_up=False, response_ms=None, error="refused",
        details={"verifying": True, "passed": True},  # confirms it -- counts
    )
    stats = await db.get_monitor_stats(name, days=365)
    assert stats["total_checks"] == 2  # up + the confirming down, not the probe
    assert stats["total_down"] == 1  # the confirming check counts as down
    assert stats["outages"] == 1  # and is detected as the real up->down transition
    assert stats["outages"] == 1


async def test_get_aggregate_stats_real_multi_monitor_query():
    name_a = _unique_name("agg-a")
    name_b = _unique_name("agg-b")
    for name in (name_a, name_b):
        state = await db.load_state(name, "http")
        await db.save_state(state)
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(),
            status="up", is_up=True, response_ms=20.0,
        )
    result = await db.get_aggregate_stats([name_a, name_b], [("365d", 365)])
    assert result["uptime_pct"]["365d"] == 100.0


async def test_get_checks_paginated_state_changes_only_real_lag():
    """The state_changes_only branch's LAG()-based transition-detection
    query, against real data."""
    name = _unique_name("paginated")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-10),
        status="up", is_up=True, response_ms=10.0,
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-5),
        status="up", is_up=True, response_ms=10.0,  # no transition -- should be excluded
    )
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="down", is_up=False, response_ms=None, error="x",  # transition -- included
    )
    result = await db.get_checks_paginated(name, state_changes_only=True)
    # First check (no prior status) + the down transition = 2, the
    # repeated "up" in between is correctly excluded.
    assert result["total"] == 2


async def test_delete_monitor_cascades_to_checks():
    name = _unique_name("cascade")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="up", is_up=True, response_ms=10.0,
    )
    await db.delete_monitor(name)
    assert name not in await db.get_all_monitor_names()
    # ON DELETE CASCADE should have removed the check row too, not left
    # it orphaned.
    checks = await db.get_recent_checks(name, hours=24)
    assert checks == []


async def test_prune_old_checks_real_delete():
    name = _unique_name("prune")
    state = await db.load_state(name, "http")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name, check_time="2020-01-01T00:00:00+00:00",
        status="up", is_up=True, response_ms=10.0,
    )
    await db.prune_old_checks(name, retention_days=30)
    checks = await db.get_recent_checks(name, hours=999999)
    assert checks == []


async def _count_notice_rows(key: str) -> int:
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM system_notices WHERE notice_key = %s", (key,)
            )
            return (await cur.fetchone())[0]


async def _forget_notice(key: str) -> None:
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM system_notices WHERE notice_key = %s", (key,)
            )


# --- System notices and version detection (src/db_support.py) -------------------------
#
# The three database functions behind the end-of-support notices
# (get_server_version / has_system_notice / record_system_notice) have to
# work on every supported server version, not just the newest. These run
# against whichever version CI points this file at.


def _lifecycle_cycles() -> dict:
    return db_support.load_lifecycle()["engines"]["mariadb"]["cycles"]


async def test_server_version_is_recognised_by_the_support_table():
    """What the real server reports parses to a series that the shipped
    end-of-support table knows. If this fails on a brand-new release, the
    table (src/db_lifecycle.json) needs refreshing from endoflife.date."""
    raw = await db.get_server_version()
    version = db_support.parse_server_version(raw)
    assert version is not None, f"unrecognised version string {raw!r}"
    assert version.engine == "mariadb", raw
    assert version.cycle in _lifecycle_cycles(), (
        f"{raw!r} -> {version.cycle} is missing from src/db_lifecycle.json"
    )


async def test_system_notice_is_remembered_and_recording_twice_is_harmless():
    key = f"itest-{uuid.uuid4().hex}"
    assert await db.has_system_notice(key) is False
    await db.record_system_notice(key)
    assert await db.has_system_notice(key) is True
    await db.record_system_notice(key)  # a second record must not raise
    assert await db.has_system_notice(key) is True
    assert await _count_notice_rows(key) == 1
    await _forget_notice(key)
    assert await db.has_system_notice(key) is False


async def test_check_and_notify_end_to_end_on_the_real_server(monkeypatch):
    """The whole path -- ask the server its version, find it in the table,
    pick the due threshold, send, remember -- against the real database."""
    sent = []

    async def fake_send(config, title, body):
        sent.append((title, body))
        return 1

    # db_support talks to whatever `src.db` resolved to; point it at the
    # backend this file is testing.
    monkeypatch.setattr(db_support, "db", db)
    monkeypatch.setattr(db_support, "send_system_notice", fake_send)

    version = db_support.parse_server_version(await db.get_server_version())
    assert version is not None
    eol = date.fromisoformat(_lifecycle_cycles()[version.cycle]["eol"])
    key = f"db-eol:{version.engine}:{version.cycle}:eol"
    await _forget_notice(key)  # a previous run on this database mustn't hide it

    config = {"global": {}}
    assert await db_support.check_and_notify(config, today=eol) == key
    assert len(sent) == 1
    assert version.cycle in sent[0][0]
    # Same day again (a restart, say): remembered, so nothing more is sent.
    assert await db_support.check_and_notify(config, today=eol) is None
    assert len(sent) == 1
    await _forget_notice(key)


# --- check_hourly: the summary the dashboard statistics read --------------------------


async def _insert_mixed_history(name: str) -> None:
    """One monitor with every kind of check the statistics treat differently."""
    state = await db.load_state(name, "http")
    await db.save_state(state)
    # (minutes ago, status, is_up, response_ms, details)
    history = [
        (5, "200", True, 12.5, None),
        (6, "200", True, None, None),
        (7, "503", False, None, {"status_code": 503}),
        (8, "timeout", False, None, None),
        (9, "maintenance", None, None, None),
        (10, "inactive", None, None, None),
        (11, "503", False, None, {"verifying": True}),
        (12, "503", False, None, {"verifying": True, "passed": True}),
        (13, "200", True, 7.0, {"verifying": False}),
        (125, "200", True, 100.0, None),
        (125, "503", False, None, None),
        (50 * 60, "200", True, 50.0, None),
    ]
    for minutes_ago, status, is_up, response_ms, details in history:
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(-minutes_ago), status=status,
            is_up=is_up, response_ms=response_ms, details=details,
        )


async def _hourly_rows(name: str) -> list[tuple]:
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT hour_start, up_count, down_count, stat_total, stat_up, "
                "stat_down, resp_sum, resp_count FROM check_hourly "
                "WHERE monitor_name = %s ORDER BY hour_start",
                (name,),
            )
            return [tuple(row) for row in await cur.fetchall()]


async def test_hourly_summary_built_by_backfill_matches_the_one_kept_by_insert_check():
    """The summary is kept up to date two ways: incrementally by
    insert_check() (Python rules) and, on a database that predates it, by
    one INSERT ... SELECT over the existing checks (SQL rules). They must
    agree on what each check counts for."""
    name = _unique_name("hourly-backfill")
    await _insert_mixed_history(name)
    incremental = await _hourly_rows(name)
    assert incremental

    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM check_hourly")
            await db._backfill_check_hourly(cur)

    rebuilt = await _hourly_rows(name)
    assert [row[:6] for row in rebuilt] == [row[:6] for row in incremental]
    assert [row[6] for row in rebuilt] == pytest.approx([row[6] for row in incremental])
    assert [row[7] for row in rebuilt] == [row[7] for row in incremental]


async def test_bulk_functions_return_each_monitors_own_values():
    name_a = _unique_name("bulk-a")
    name_b = _unique_name("bulk-b")
    await _insert_mixed_history(name_a)
    state = await db.load_state(name_b, "ping")
    await db.save_state(state)
    await db.insert_check(
        monitor_name=name_b, check_time=_now_iso(-3), status="up",
        is_up=True, response_ms=2.5,
    )
    names = [name_a, name_b, "never-existed"]
    now = datetime.now(timezone.utc)

    states = await db.load_states([(name_a, "http"), (name_b, "ping"), ("never-existed", "tcp")])
    assert states[name_a] == await db.load_state(name_a, "http")
    assert states["never-existed"].status == "unknown"

    # the newest check of each monitor was inserted with these response times
    assert await db.get_last_response_ms_many(names) == {
        name_a: 12.5, name_b: 2.5, "never-existed": None,
    }

    for days in (1, 7, 90):
        many = await db.get_uptime_pct_many(names, days, 2)
        for name in names:
            stats = await db.get_monitor_stats(name, days=days)
            assert many[name] == stats["uptime_pct"]

    bars = await db.get_hourly_bar_statuses(names, 60, now=now)
    for name in names:
        single = await db.get_hourly_bars(name, hours=60, now=now)
        assert bars[name] == [bar["status"] for bar in single]


async def test_aggregate_stats_combine_the_monitors_counts():
    name_a = _unique_name("agg-a")
    name_b = _unique_name("agg-b")
    await _insert_mixed_history(name_a)
    state = await db.load_state(name_b, "ping")
    await db.save_state(state)
    for minutes_ago in (3, 4):
        await db.insert_check(
            monitor_name=name_b, check_time=_now_iso(-minutes_ago), status="down",
            is_up=False,
        )

    periods = [("24h", 1), ("7d", 7), ("90d", 90)]
    agg = await db.get_aggregate_stats([name_a, name_b], periods, 4, 1)
    for key, days in periods:
        stats_a = await db.get_monitor_stats(name_a, days=days, uptime_decimals=4)
        stats_b = await db.get_monitor_stats(name_b, days=days, uptime_decimals=4)
        total = stats_a["total_checks"] + stats_b["total_checks"]
        up = stats_a["total_up"] + stats_b["total_up"]
        assert agg["uptime_pct"][key] == round(up / total * 100, 4)


async def test_prune_old_checks_also_prunes_the_hourly_summary():
    name = _unique_name("hourly-prune")
    await _insert_mixed_history(name)
    before = await _hourly_rows(name)
    assert len(before) >= 3

    await db.prune_old_checks(name, 1)

    after = await _hourly_rows(name)
    # the 50-hour-old hour is gone; the hours inside the last day remain
    assert 0 < len(after) < len(before)
    assert min(row[0] for row in after) >= min(row[0] for row in before)
    assert (await db.get_uptime_pct_many([name], 90, 2))[name] > 0


# --- check_changes: the state-change check log ----------------------------------------


_STATE_CHANGE_HISTORY = [
    # (minutes ago, status, is_up, details): oldest first
    (60, "200", True, None),
    (50, "200", True, None),
    (40, "503", False, None),
    (30, "503", False, None),
    (25, "503", False, {"verifying": True}),
    (20, "200", True, None),
    (15, "maintenance", None, None),
    (14, "maintenance", None, None),
    (10, "200", True, None),
    (5, "200", True, {"verifying": False}),
]


async def _insert_state_change_history(name: str) -> None:
    state = await db.load_state(name, "http")
    await db.save_state(state)
    for minutes_ago, status, is_up, details in _STATE_CHANGE_HISTORY:
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(-minutes_ago), status=status,
            is_up=is_up, details=details,
        )


async def _window_function_state_changes(name: str) -> list[tuple]:
    """The window-function rule that check_changes replaces, run directly over
    the checks (kept here as the reference implementation)."""
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT check_time, status FROM (
                    SELECT check_time, status, is_up, details,
                           LAG(status) OVER (ORDER BY check_time) AS prev_status,
                           LAG(is_up) OVER (ORDER BY check_time) AS prev_is_up
                    FROM checks WHERE monitor_name = %s
                ) AS t
                WHERE prev_status IS NULL
                    OR NOT (is_up <=> prev_is_up)
                    OR JSON_EXTRACT(details, '$.verifying') = true
                ORDER BY check_time DESC
                """,
                (name,),
            )
            return [(row[0], row[1]) for row in await cur.fetchall()]


async def test_state_change_log_matches_the_window_function_rule():
    name = _unique_name("changes")
    await _insert_state_change_history(name)

    expected = await _window_function_state_changes(name)
    assert len(expected) >= 5  # first check, down, verifying, up, maintenance edges

    result = await db.get_checks_paginated(name, page=1, per_page=50, state_changes_only=True)
    assert result["total"] == len(expected)
    assert [c["status"] for c in result["checks"]] == [status for _, status in expected]


async def test_state_change_list_built_by_backfill_matches_the_one_kept_by_insert_check():
    name = _unique_name("changes-backfill")
    await _insert_state_change_history(name)
    before = await db.get_checks_paginated(name, page=1, per_page=50, state_changes_only=True)

    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM check_changes")
            await db._backfill_check_changes(cur)

    after = await db.get_checks_paginated(name, page=1, per_page=50, state_changes_only=True)
    assert after["total"] == before["total"]
    assert [(c["time"], c["status"]) for c in after["checks"]] == [
        (c["time"], c["status"]) for c in before["checks"]
    ]


async def test_all_monitors_state_change_log_includes_each_monitors_changes():
    name_a = _unique_name("changes-all-a")
    name_b = _unique_name("changes-all-b")
    await _insert_state_change_history(name_a)
    await _insert_state_change_history(name_b)

    result = await db.get_all_checks_paginated(page=1, per_page=1000, state_changes_only=True)

    by_monitor = {}
    for check in result["checks"]:
        by_monitor.setdefault(check["monitor"], []).append(check["status"])
    expected = [status for _, status in await _window_function_state_changes(name_a)]
    assert by_monitor[name_a] == expected
    assert by_monitor[name_b] == expected


async def test_pruning_a_check_removes_its_state_change_row():
    name = _unique_name("changes-prune")
    await _insert_state_change_history(name)
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(-50 * 60), status="503", is_up=False,
    )
    before = await db.get_checks_paginated(name, page=1, per_page=50, state_changes_only=True)

    await db.prune_old_checks(name, 1)

    after = await db.get_checks_paginated(name, page=1, per_page=50, state_changes_only=True)
    assert after["total"] == before["total"] - 1


async def test_second_init_schema_prints_no_driver_warnings():
    """Starting against a database that already has its tables must not make
    the driver print "already exists" warnings. The fixture has already run
    init_schema() once, so this is the second run."""
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await db.init_schema()

    messages = [str(w.message) for w in caught]
    assert not [m for m in messages if "already exists" in m or "Duplicate key" in m]


async def _total_checks() -> int:
    return (await db.get_all_checks_paginated(page=1, per_page=1))["total"]


async def _real_row_count() -> int:
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT COUNT(*) FROM checks")
            return (await cur.fetchone())[0]


async def test_total_of_all_checks_follows_inserts_prunes_and_deleted_monitors():
    """The total in the list of all checks comes from the counter, so it has to
    move with every way a check row appears or disappears."""
    name = _unique_name("total")
    await db.save_state(await db.load_state(name, "http"))
    start = await _total_checks()

    for minute in range(5):
        await db.insert_check(
            monitor_name=name,
            check_time=f"2020-01-01T00:0{minute}:00+00:00",
            status="up", is_up=True, response_ms=10.0,
        )
    assert await _total_checks() == start + 5

    await db.prune_old_checks(name, retention_days=30)
    assert await _total_checks() == start

    for minute in range(3):
        await db.insert_check(
            monitor_name=name, check_time=_now_iso(-minute),
            status="up", is_up=True, response_ms=10.0,
        )
    assert await _total_checks() == start + 3

    await db.delete_monitor(name)
    assert await _total_checks() == start
    assert await _total_checks() == await _real_row_count()


async def test_many_checks_recorded_at_once_all_succeed_and_are_all_counted():
    """Every check updates the one counter row. MariaDB 11.6 and newer fail an
    update to a row another transaction changed after this one's first read
    (error 1020), so this runs many transactions at the same time."""
    import asyncio

    names = [_unique_name(f"conc{i}") for i in range(40)]
    start = await _total_checks()

    async def record(name):
        state = await db.load_state(name, "http")
        async with db.transaction() as conn:
            await db.save_state(state, conn=conn)
            await db.insert_check(
                monitor_name=name, check_time=_now_iso(), status="200",
                is_up=True, response_ms=10.0, conn=conn,
            )

    for _ in range(3):
        results = await asyncio.gather(
            *(record(n) for n in names), return_exceptions=True
        )
        assert [r for r in results if isinstance(r, Exception)] == []

    assert await _total_checks() == start + 120
    assert await _total_checks() == await _real_row_count()


async def test_pruning_and_deleting_while_checks_are_recorded_never_fails():
    """A DELETE locks the place in the index where another monitor's next check goes,
    so the two have to take their locks in the same order or MariaDB fails one."""
    import asyncio

    base = _unique_name("lock")
    pruned = [f"{base}-{i:02d}b" for i in range(10)]
    checked = [f"{base}-{i:02d}a" for i in range(10)]  # each sorts just before one

    async def record(name, minutes=0):
        state = await db.load_state(name, "http")
        async with db.transaction() as conn:
            await db.save_state(state, conn=conn)
            await db.insert_check(
                monitor_name=name, check_time=_now_iso(minutes), status="200",
                is_up=True, response_ms=10.0, conn=conn,
            )

    two_days = -2 * 24 * 60
    for round_ in range(5):
        for name in pruned:
            await record(name, two_days)
        remove = db.delete_monitor if round_ == 4 else (
            lambda name: db.prune_old_checks(name, retention_days=1)
        )
        results = await asyncio.gather(
            *(work for pair in zip(checked, pruned) for work in (
                record(pair[0]), remove(pair[1]), record(pair[0]),
            )),
            return_exceptions=True,
        )
        assert [r for r in results if isinstance(r, Exception)] == []

    assert await _total_checks() == await _real_row_count()


async def test_a_check_that_fails_to_insert_is_not_counted():
    """The counter is updated before the insert, so a failed insert (here, a
    monitor that does not exist) has to take the count back with it."""
    start = await _total_checks()
    with pytest.raises(Exception):
        await db.insert_check(
            monitor_name=_unique_name("missing"), check_time=_now_iso(),
            status="up", is_up=True, response_ms=10.0,
        )
    assert await _total_checks() == start


async def test_a_missing_counter_is_rebuilt_from_the_table_on_the_next_start():
    """A database from before the counter table existed has checks and no
    counter row. init_schema() counts them once."""
    name = _unique_name("recount")
    await db.save_state(await db.load_state(name, "http"))
    await db.insert_check(
        monitor_name=name, check_time=_now_iso(),
        status="up", is_up=True, response_ms=10.0,
    )
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM check_total")

    await db.init_schema()

    assert await _total_checks() == await _real_row_count()


async def test_alert_log_records_pages_prunes_and_goes_with_its_monitor():
    name = _unique_name("alerts")
    other = _unique_name("alerts-other")
    for n in (name, other):
        await db.save_state(await db.load_state(n, "http"))

    await db.insert_alert_log(name, "down", [("email", True), ("discord", False)])
    await db.insert_alert_log(name, "recovery", [("discord", True)])
    await db.insert_alert_log(other, "down", [("ntfy", True)])

    page = await db.get_alerts_paginated(page=1, per_page=2, monitor_name=name)
    assert page["total"] == 3 and page["total_pages"] == 2
    assert [a["kind"] for a in page["alerts"]] == ["recovery", "down"]
    assert page["alerts"][0]["monitor"] == name
    assert page["alerts"][0]["accepted"] is True
    assert page["alerts"][1]["accepted"] is False

    everything = await db.get_alerts_paginated(page=1, per_page=1000)
    assert {a["monitor"] for a in everything["alerts"]} >= {name, other}

    # Old alerts go with the monitor's old checks, and only that monitor's.
    await db.prune_old_checks(name, retention_days=0)
    assert (await db.get_alerts_paginated(monitor_name=name))["total"] == 0
    assert (await db.get_alerts_paginated(monitor_name=other))["total"] == 1

    await db.delete_monitor(other)
    assert (await db.get_alerts_paginated(monitor_name=other))["total"] == 0


async def test_names_that_differ_in_capitals_or_accents_are_separate_monitors():
    base = _unique_name("exact")
    names = [f"{base}-Cafe", f"{base}-Café", f"{base}-cafe"]
    for name in names:
        await db.save_state(await db.load_state(name, "http"))
    assert set(names) <= set(await db.get_all_monitor_names())
    # Removed again, so a later test can give the columns their old collation.
    for name in names:
        await db.delete_monitor(name)


@pytest.mark.parametrize("collation", ["utf8mb4_general_ci", "utf8mb4_uca1400_ai_ci"])
async def test_migration_gives_an_old_database_exact_names_and_keeps_history(
    collation, monkeypatch
):
    """A database made by 1.0.3 compares names without capitals, so a monitor renamed
    from "Web" to "web" kept "Web" in `monitors` and wrote "web" in its newer rows."""
    base = _unique_name("migrate")
    old, new = f"{base}-Web", f"{base}-web"
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [new])
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            for table, key in db._NAME_FOREIGN_KEYS:
                await cur.execute(f"ALTER TABLE {table} DROP FOREIGN KEY {key}")
            for table, column in [("monitors", "name")] + [
                (t, "monitor_name") for t in db._NAME_CHILDREN
            ]:
                await cur.execute(
                    f"ALTER TABLE {table} MODIFY {column} VARCHAR(255) "
                    f"CHARACTER SET utf8mb4 COLLATE {collation} NOT NULL"
                )
    state = await db.load_state(old, "http")
    await db.save_state(state)
    await db.insert_check(monitor_name=old, check_time=_now_iso(-10),
                          status="200", is_up=True, response_ms=1.0)
    await db.insert_check(monitor_name=new, check_time=_now_iso(),
                          status="200", is_up=True, response_ms=1.0)

    await db.init_schema()
    await db.init_schema()  # running it again changes nothing

    stored = await db.get_all_monitor_names()
    assert new in stored and old not in stored
    assert len(await db.get_recent_checks(new, hours=24)) == 2
    assert await db.get_recent_checks(old, hours=24) == []


async def _old_name_columns(collation: str) -> None:
    """Give the monitor name columns the collation of a database made before 1.0.4."""
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            for table, key in db._NAME_FOREIGN_KEYS:
                await cur.execute(f"ALTER TABLE {table} DROP FOREIGN KEY {key}")
            for table, column in [("monitors", "name")] + [
                (t, "monitor_name") for t in db._NAME_CHILDREN
            ]:
                await cur.execute(
                    f"ALTER TABLE {table} MODIFY {column} VARCHAR(255) "
                    f"CHARACTER SET utf8mb4 COLLATE {collation} NOT NULL"
                )


async def test_migration_matches_names_as_the_old_collation_did(monkeypatch):
    """uca1400, the default on MariaDB 11.5 and newer, has "ß" equal to "ss" and tells
    emoji apart. Matching with another collation would merge or strand rows."""
    base = _unique_name("uca")
    red, green = f"{base}-🔴", f"{base}-🟢"
    old, new = f"{base}-Strasse", f"{base}-Straße"
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [red, green, new])
    await _old_name_columns("utf8mb4_uca1400_ai_ci")
    for name in (red, green, old):
        await db.save_state(await db.load_state(name, "http"))
    for name in (red, green, new):
        await db.insert_check(monitor_name=name, check_time=_now_iso(),
                              status="200", is_up=True, response_ms=1.0)

    await db.init_schema()

    stored = await db.get_all_monitor_names()
    assert {red, green, new} <= set(stored) and old not in stored
    for name in (red, green, new):
        assert len(await db.get_recent_checks(name, hours=24)) == 1
        await db.delete_monitor(name)


async def test_migration_runs_before_the_tables_an_old_database_lacks_are_created(
    monkeypatch,
):
    """A database from 1.0.1 has no alert_log. It can't be created with a foreign key
    to a name column that still has the old collation."""
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [])
    name = _unique_name("lacking")
    async with db._pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DROP TABLE alert_log, check_hourly")
            await cur.execute("ALTER TABLE checks DROP FOREIGN KEY fk_monitor")
            for table, column in [
                ("monitors", "name"), ("checks", "monitor_name"),
                ("check_changes", "monitor_name"),
            ]:
                await cur.execute(
                    f"ALTER TABLE {table} MODIFY {column} VARCHAR(255) "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci NOT NULL"
                )
    await db.save_state(await db.load_state(name, "http"))

    await db.init_schema()

    await db.insert_check(monitor_name=name, check_time=_now_iso(),
                          status="200", is_up=True, response_ms=1.0)
    await db.insert_alert_log(name, "down", [("email", True)])
    await db.delete_monitor(name)


@pytest.mark.parametrize("collation", ["utf8mb4_general_ci", "utf8mb4_uca1400_ai_ci"])
async def test_migration_gives_a_shared_history_to_the_first_listed(
    collation, monkeypatch
):
    """1.0.3 let "Cafe" and "Café" both be configured, with one history."""
    base = _unique_name("shared")
    plain, accented = f"{base}-Cafe", f"{base}-Café"
    added = f"{base}-CAFE"  # listed first, and new with this start
    monkeypatch.setattr(
        db, "configured_monitor_names", lambda: [added, accented, plain]
    )
    await _old_name_columns(collation)
    state = await db.load_state(plain, "http")
    state.status = "500"
    await db.save_state(state)
    for minutes, name, status in [
        (-40, accented, "200"), (-30, plain, "200"), (-20, accented, "200"),
        (-10, plain, "500"),
    ]:
        await db.insert_check(monitor_name=name, check_time=_now_iso(minutes),
                              status=status, is_up=status == "200", response_ms=1.0)

    await db.init_schema()
    await db.init_schema()

    stored = set(await db.get_all_monitor_names())
    assert accented in stored and plain not in stored
    assert len(await db.get_recent_checks(accented, hours=24)) == 4
    assert (await db.load_state(accented, "http")).status == "200"
    assert (await db.load_state(plain, "http")).total_checks == 0
    await db.delete_monitor(accented)


async def test_migration_stops_before_changing_anything_without_monitors_yaml(
    monkeypatch,
):
    base = _unique_name("noyaml")
    plain, accented = f"{base}-Cafe", f"{base}-Café"
    await _old_name_columns("utf8mb4_general_ci")
    await db.save_state(await db.load_state(plain, "http"))
    for name in (plain, accented):
        await db.insert_check(monitor_name=name, check_time=_now_iso(),
                              status="401", is_up=True, response_ms=1.0)

    monkeypatch.setattr(db, "configured_monitor_names", lambda: None)
    with pytest.raises(RuntimeError, match="monitors.yaml"):
        await db.init_schema()

    monkeypatch.setattr(db, "configured_monitor_names", lambda: [plain, accented])
    await db.init_schema()
    assert len(await db.get_recent_checks(plain, hours=24)) == 2
    await db.delete_monitor(plain)


async def test_migration_keeps_the_history_of_a_monitor_renamed_and_not_yet_checked(
    monkeypatch,
):
    base = _unique_name("renamed")
    old, new = f"{base}-Web", f"{base}-web"
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [new])
    await _old_name_columns("utf8mb4_general_ci")
    await db.save_state(await db.load_state(old, "http"))
    await db.insert_check(monitor_name=old, check_time=_now_iso(),
                          status="200", is_up=True, response_ms=1.0)

    await db.init_schema()

    assert len(await db.get_recent_checks(new, hours=24)) == 1
    await db.delete_monitor(new)


async def test_migration_passes_over_a_first_listed_monitor_that_was_never_checked(
    monkeypatch,
):
    base = _unique_name("idle")
    idle, running = f"{base}-Cafe", f"{base}-Café"
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [idle, running])
    await _old_name_columns("utf8mb4_general_ci")
    await db.save_state(await db.load_state(idle, "http"))
    for minutes, name, status in [(-20, running, "500"), (-10, idle, "inactive")]:
        await db.insert_check(monitor_name=name, check_time=_now_iso(minutes),
                              status=status, is_up=None, response_ms=None)

    await db.init_schema()

    assert len(await db.get_recent_checks(running, hours=24)) == 2
    assert (await db.load_state(running, "http")).status == "500"
    await db.delete_monitor(running)


async def test_migration_knows_a_first_listed_monitor_whose_capitals_changed(
    monkeypatch,
):
    base = _unique_name("recap")
    renamed, other = f"{base}-Cafe", f"{base}-Café"
    before = f"{base}-cafe"
    monkeypatch.setattr(db, "configured_monitor_names", lambda: [renamed, other])
    await _old_name_columns("utf8mb4_general_ci")
    await db.save_state(await db.load_state(before, "http"))
    for minutes, name, status in [(-20, before, "200"), (-10, other, "500")]:
        await db.insert_check(monitor_name=name, check_time=_now_iso(minutes),
                              status=status, is_up=status == "200", response_ms=1.0)

    await db.init_schema()

    assert len(await db.get_recent_checks(renamed, hours=24)) == 2
    assert (await db.load_state(renamed, "http")).status == "200"
    await db.delete_monitor(renamed)
