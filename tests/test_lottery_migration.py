"""旧库加列与 economy_ops 建表测试。"""

import sqlite3

import pytest

from astrbot_plugin_faith_ladder.db_manager import (
    MIGRATION_IDENTITY,
    MIGRATION_ITEM_GRADE,
    MIGRATION_ITEM_NAMES,
    DatabaseManager,
)


def _raw(db_path, sql, params=()):
    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.execute(sql, params)
        rows = cursor.fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_columns_and_tables_created(temp_data_dir):
    db = DatabaseManager(temp_data_dir)
    await db.initialize()
    try:
        async with db._db.execute("PRAGMA table_info(players)") as cursor:
            players = {r[1] for r in await cursor.fetchall()}
        assert {"faith_points", "lottery_pity"} <= players
        async with db._db.execute("PRAGMA table_info(score_history)") as cursor:
            history = {r[1] for r in await cursor.fetchall()}
        assert "faith_change" in history
        assert await db._table_exists("economy_ops") is True
        assert await db._table_exists("lottery_group_stats") is True
        assert await db.get_lottery_group_invested("g1") == 0
        assert await db._table_exists("lottery_pool") is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_old_players_table_is_extended(temp_data_dir):
    db_path = temp_data_dir / "ladder.db"
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE players (
            player_id TEXT NOT NULL, group_id TEXT NOT NULL, player_name TEXT NOT NULL,
            class TEXT, faith TEXT, specific_faith TEXT,
            ladder_score INTEGER DEFAULT 0, pilgrimage_score INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            oathbreaker INTEGER DEFAULT 0, qq_id TEXT,
            PRIMARY KEY (player_id, group_id)
        );
        INSERT INTO players (player_id, group_id, player_name)
            VALUES ('u1', 'g1', 'Alice');
    """)
    con.commit()
    con.close()

    db = DatabaseManager(temp_data_dir)
    await db.initialize()
    try:
        player = await db.get_player("g1", "u1")
        assert player is not None
        assert player.faith_points == 0
        assert player.lottery_pity == 0
        assert await db.get_lottery_group_invested("g1") == 0
        status, balance = await db.update_faith_points("g1", "u1", 123, "test", "old")
        assert (status, balance) == ("ok", 123)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_lottery_needs_no_extra_migration_ledger_entries(temp_data_dir):
    db = DatabaseManager(temp_data_dir)
    await db.initialize()
    await db.close()
    rows = _raw(temp_data_dir / "ladder.db", "SELECT name FROM schema_migrations")
    assert {r[0] for r in rows} == {MIGRATION_ITEM_NAMES, MIGRATION_ITEM_GRADE, MIGRATION_IDENTITY}
