"""Watchlist aliases stay canonical through migration, writes and restarts."""
import sqlite3

import pytest

from db import Database, DatabaseError


@pytest.fixture
async def database(tmp_path):
    db = Database(tmp_path / "watchlist.db")
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


def legacy_database(path, rows):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE watchlist (ticker TEXT PRIMARY KEY, added_at TEXT NOT NULL)")
        conn.executemany("INSERT INTO watchlist VALUES (?, ?)", rows)


async def test_migration_merges_aliases_preserves_earliest_dates_and_survives_restart(tmp_path):
    path = tmp_path / "legacy.db"
    legacy_database(path, [
        ("BRK.B", "2026-12-02T12:00:00"),
        ("BRK-B", "2026-12-01T12:00:00"),
        (" brk/b ", "2026-12-03T12:00:00"),
        ("HEI.A", "2026-12-01T13:00:00"),
        ("HEI-A", "2026-12-02T13:00:00"),
        (" aapl ", "2026-12-04T12:00:00"),
    ])
    expected = [
        {"ticker": "BRK.B", "added_at": "2026-12-01T12:00:00"},
        {"ticker": "HEI.A", "added_at": "2026-12-01T13:00:00"},
        {"ticker": "AAPL", "added_at": "2026-12-04T12:00:00"},
    ]
    for _ in range(2):
        db = Database(path)
        try:
            await db.connect()
            assert await db._query("SELECT * FROM watchlist ORDER BY added_at") == expected
            assert await db.get_watchlist() == ["BRK.B", "HEI.A", "AAPL"]
        finally:
            await db.close()


async def test_migration_failure_restores_original_rows_and_still_starts(tmp_path, caplog):
    """Spelling is cosmetic; a bot that will not start manages no positions."""
    path = tmp_path / "legacy.db"
    original = [("BRK-B", "2026-12-01T12:00:00"), ("HEI-A", "2026-12-02T12:00:00")]
    legacy_database(path, original)
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TRIGGER refuse_normalized_hei BEFORE INSERT ON watchlist
                        WHEN NEW.ticker = 'HEI.A'
                        BEGIN SELECT RAISE(ABORT, 'injected migration failure'); END""")
    db = Database(path)
    try:
        await db.connect()
        assert "injected migration failure" in caplog.text
        # The first replacement insert succeeded before the second failed.
        assert await db._query("SELECT * FROM watchlist ORDER BY added_at") == [
            {"ticker": ticker, "added_at": added_at} for ticker, added_at in original
        ]
        await db.add_watchlist("AAPL")                 # and the database still works
        await db.remove_watchlist("AAPL")
    finally:
        await db.close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT * FROM watchlist ORDER BY added_at").fetchall() == original


async def test_legacy_alias_can_be_deleted_and_readded_after_restart(tmp_path, monkeypatch):
    import main
    from api import routes

    path = tmp_path / "legacy.db"
    legacy_database(path, [("BRK-B", "2026-12-01T12:00:00")])
    db = Database(path)
    await db.connect()
    try:
        monkeypatch.setattr(main, "db", db)
        monkeypatch.setattr(routes, "_watchlist", await db.get_watchlist())
        await routes.remove_from_watchlist("BRK-B")
        assert routes._watchlist == await db.get_watchlist() == []
        await routes.add_to_watchlist(routes.WatchlistRequest(ticker="BRK-B"))
        await routes.add_to_watchlist(routes.WatchlistRequest(ticker="brk.b"))
        assert routes._watchlist == await db.get_watchlist() == ["BRK.B"]
    finally:
        await db.close()
    restarted = Database(path)
    try:
        await restarted.connect()
        assert await restarted.get_watchlist() == ["BRK.B"]
    finally:
        await restarted.close()


async def test_direct_writes_normalize_and_keep_original_added_at(database):
    await database.add_watchlist(" brk-b ")
    before = await database._query("SELECT * FROM watchlist")
    await database.add_watchlist("BRK/B")
    await database.add_watchlist("brk.b")
    assert await database._query("SELECT * FROM watchlist") == before
    assert await database.get_watchlist() == ["BRK.B"]
    await database.remove_watchlist(" brk/b ")
    assert await database.get_watchlist() == []


@pytest.mark.parametrize("operation", ["add", "remove"])
async def test_failed_write_does_not_change_scanner_watchlist(database, monkeypatch, operation):
    import main
    from api import routes

    await database.add_watchlist("AAPL")
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(routes, "_watchlist", ["AAPL"])
    await database._conn.execute("PRAGMA query_only=ON")
    with pytest.raises(DatabaseError):
        if operation == "add":
            await routes.add_to_watchlist(routes.WatchlistRequest(ticker="BRK-B"))
        else:
            await routes.remove_from_watchlist("AAPL")
    assert routes._watchlist == await database.get_watchlist() == ["AAPL"]


async def test_auto_add_canonicalizes_aliases(database, monkeypatch):
    import main
    from api import routes

    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main.settings, "watchlist_auto_add_min_mktcap", 1e9)
    monkeypatch.setattr(routes, "_watchlist", [])
    await main._maybe_auto_watchlist({"ticker": "brk-b", "marketcap": 2e9})
    await main._maybe_auto_watchlist({"underlying_symbol": "BRK/B", "marketcap": 2e9})
    assert routes._watchlist == await database.get_watchlist() == ["BRK.B"]


async def test_an_unsaved_auto_add_does_not_lose_the_event(database, monkeypatch, caplog):
    """The add runs inside the event handler, before the event is scored."""
    import main
    from api import routes

    scored = []
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(main.settings, "watchlist_auto_add_min_mktcap", 1e9)
    monkeypatch.setattr(routes, "_watchlist", [])
    monkeypatch.setattr(main.engine, "process_event", lambda channel, data: scored.append(channel))
    await database._conn.execute("PRAGMA query_only=ON")
    await main.process_uw_event({"channel": "options-flow",
                                 "data": {"ticker": "BRK-B", "marketcap": 2e9}})
    assert scored == ["options-flow"]
    assert routes._watchlist == []
    assert "Watchlist auto-add BRK.B not saved" in caplog.text


async def test_startup_restores_saved_names_and_adds_the_missing_universe(database, monkeypatch):
    import main
    from api import routes
    from signals.earnings_universe import tickers

    await database.add_watchlist("HEI-A")
    await database.add_watchlist("AAPL")
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(routes, "_watchlist", ["STALE"])
    await main._restore_watchlist()
    assert routes._watchlist[:2] == ["HEI.A", "AAPL"]
    assert len(routes._watchlist) == len(set(routes._watchlist))
    assert set(routes._watchlist) == {"HEI.A", *tickers()} == set(await database.get_watchlist())


async def test_a_database_that_fails_at_startup_still_leaves_names_to_scan(database, monkeypatch, caplog):
    import main
    from api import routes
    from signals.earnings_universe import tickers

    async def unreadable():
        raise DatabaseError("Required database query failed")
    monkeypatch.setattr(main, "db", database)
    monkeypatch.setattr(database, "get_watchlist", unreadable)
    monkeypatch.setattr(routes, "_watchlist", [])
    await database._conn.execute("PRAGMA query_only=ON")
    await main._restore_watchlist()
    assert routes._watchlist == tickers()
    assert "Watchlist restore failed" in caplog.text


async def test_an_unreadable_watchlist_is_not_an_empty_one(database):
    await database.add_watchlist("AAPL")
    await database._exec("ALTER TABLE watchlist RENAME TO moved", strict=True)
    with pytest.raises(DatabaseError):
        await database.get_watchlist()


async def test_startup_fills_the_watchlist_before_anything_runs(tmp_path, monkeypatch):
    import main

    class Reached(Exception):
        """Stops the startup here: no background task is created."""

    async def restore():
        raise Reached

    async def verified():
        return None
    db = Database(tmp_path / "startup.db")
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "wait_for_broker_account", verified)
    monkeypatch.setattr(main, "_restore_watchlist", restore)
    try:
        with pytest.raises(Reached):
            async with main.lifespan(main.app):
                pytest.fail("started without a watchlist")
    finally:
        await db.close()
