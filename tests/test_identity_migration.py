"""4.1.5 老库迁移与实际换绑的持久化检查。"""
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_faith_ladder import db_manager as module
from astrbot_plugin_faith_ladder.player_ids import MIGRATION_IDENTITY


async def old_database(db):
    await db.upsert_player('100', '102', 'A')
    await db.upsert_player('100', '101', 'B')
    await db.upsert_player('100', 'name:C', 'C')
    await db.upsert_player('200', '102', 'Other')
    await db.add_item('100', '102', 'Gem', 2, grade='A')
    await db.add_item('100', '101', 'Gem', 3, grade='A')
    await db.add_item('200', '102', 'Gem', 4, grade='A')
    await db.add_status('100', '102', 'status', 3)
    await db.update_scores('100', '102', 10, 0, '102')
    await db.record_prayer_hit('100', '102', 0)
    await db.record_gift_accept('100', '102')
    await db.save_economy_op('100', '102', '102', '1', 'draw', 'ok')
    await db.create_wish_team('100', 'Team', 3, '102', 'A', '2030-01-01', '2029-12-29', 3)
    await db.close()
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.executescript('''
            DROP INDEX uq_players_name;
            DROP TABLE pending_gifts;
            CREATE TABLE pending_gifts(group_id TEXT, receiver_id TEXT, sender_id TEXT,
                sender_name TEXT, receiver_name TEXT, items_json TEXT, created_at TIMESTAMP,
                PRIMARY KEY(group_id,receiver_id));
            INSERT INTO pending_gifts VALUES
                ('100','101','102','A','B','{"item_name":"Gem","quantity":1,"grade":"A"}','2026-01-01 01:02:03'),
                ('100','102','101','B','A','{"item_name":"Gem","quantity":2,"grade":"A"}','2026-01-01 01:02:04');
            UPDATE players SET qq_id='101' WHERE group_id='100' AND player_id='102';
            UPDATE players SET qq_id='102' WHERE group_id='100' AND player_id='101';
        ''')
        conn.execute('DELETE FROM schema_migrations WHERE name=?', (MIGRATION_IDENTITY,))
        conn.commit()


async def assert_associations(db, a, b):
    assert (await db.get_player('100', a)).player_name == 'A'
    assert (await db.get_player('100', b)).player_name == 'B'
    assert (await db.get_player_items('100', a))[0]['quantity'] == 2
    assert (await db.get_player_items('100', b))[0]['quantity'] == 3
    assert (await db.get_player_items('200', '102'))[0]['quantity'] == 4
    assert await db.get_player_statuses('100', a)
    assert await db.has_prayer_hit_today('100', a)
    assert await db.count_gift_accepts_today('100', a) == 1
    assert await db.get_economy_op('100', a, 'draw', '1')
    async with db._db.execute('SELECT player_id, operator_id FROM score_history') as cur:
        assert await cur.fetchall() == [(a, '102')]
    assert (await db.get_player_active_wish_team('100', a))['leader_id'] == a
    gift = await db.get_pending_gift('100', b)
    assert gift['sender_id'] == a and gift['items']['grade'] == 'A'
    assert gift['created_at'] == '2026-01-01 01:02:03'
    other = await db.get_pending_gift('100', a)
    assert other['sender_id'] == b and other['items']['quantity'] == 2
    assert gift['gift_id'] and gift['gift_id'] != other['gift_id']
    return gift['gift_id']


async def test_legacy_swap_bind_rebind_and_restart(db_manager):
    db = db_manager
    await old_database(db)
    await db.initialize()
    backups = list(db.data_dir.glob('pre-4.1.5-*.db'))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as conn:
        assert conn.execute("SELECT player_id FROM players WHERE qq_id='101'").fetchone() == ('102',)
    original = await assert_associations(db, '101', '102')
    assert await db.get_player('100', 'name:C')
    assert await db.set_player_qq('100', 'name:C', '103')
    assert not await db.get_player('100', 'name:C')
    assert (await db.rebind_player_qq('100', '101', '104'))[0]
    await db.close()
    await db.initialize()
    assert await assert_associations(db, '104', '102') == original
    assert not await db.get_player('100', '101')
    assert (await db.get_player('100', '103')).qq_id == '103'
    assert list(db.data_dir.glob('pre-4.1.5-*.db')) == backups


@pytest.mark.parametrize('failure', ['backup', 'migration'])
async def test_failed_upgrade_keeps_legacy_data(db_manager, monkeypatch, failure):
    db = db_manager
    await old_database(db)
    if failure == 'backup':
        monkeypatch.setattr(db, 'backup_to', AsyncMock(side_effect=OSError))
    else:
        migrate = module.migrate_ids

        async def fail(*args):
            await migrate(*args)
            raise OSError

        monkeypatch.setattr(module, 'migrate_ids', fail)
    with pytest.raises(OSError):
        await db.initialize()
    assert db._db is None
    with closing(sqlite3.connect(db.db_path)) as conn:
        assert conn.execute("SELECT player_id FROM players WHERE qq_id='101'").fetchone() == ('102',)
        assert 'gift_id' not in {row[1] for row in conn.execute('PRAGMA table_info(pending_gifts)')}
        assert not conn.execute('SELECT 1 FROM schema_migrations WHERE name=?', (MIGRATION_IDENTITY,)).fetchone()


async def test_duplicate_group_isolated_and_retry(db_manager):
    db = db_manager
    await old_database(db)
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.execute("UPDATE players SET player_name='A' WHERE player_name='B'")
        conn.commit()
    await db.initialize()
    assert db.identity_blocked('100') and not db.identity_blocked('200')
    assert not (await db.rename_player_by_name('100', 'A', 'Bad'))[0]
    assert (await db.get_player('100', '102')).qq_id == '101'
    gift_id = (await db.get_pending_gift('100', '101'))['gift_id']
    await db.close()
    await db.initialize()
    assert db.identity_blocked('100')
    assert len(list(db.data_dir.glob('pre-4.1.5-*.db'))) == 1
    assert (await db.get_pending_gift('100', '101'))['gift_id'] == gift_id
    await db.close()
    with closing(sqlite3.connect(db.db_path)) as conn:
        conn.execute("UPDATE players SET player_name='B' WHERE qq_id='102'")
        conn.commit()
    await db.initialize()
    assert not db.identity_blocked('100')
    # 人工修复后真正执行 ID 迁移的这一轮必须再取一份迁移前备份
    assert len(list(db.data_dir.glob('pre-4.1.5-*.db'))) == 2
    await assert_associations(db, '101', '102')


async def test_dirty_qq_is_treated_as_unbound(db_manager):
    """历史/手工写入的非法 qq_id 不能拿来迁移，否则真实发送者永远查不到自己。"""
    from astrbot_plugin_faith_ladder.ladder_service import LadderService

    db = db_manager
    await db.upsert_player('100', 'name:Bad', 'Bad')
    await db.upsert_player('100', 'name:Zero', 'Zero')
    await db._db.execute("UPDATE players SET qq_id='all' WHERE player_id='name:Bad'")
    await db._db.execute("UPDATE players SET qq_id='00123' WHERE player_id='name:Zero'")
    await db.commit()
    await db.close()
    await db.initialize()

    assert (await db.get_player('100', 'name:Bad')).qq_id is None
    assert (await db.get_player('100', 'name:Zero')).qq_id is None
    assert await db.get_player_by_qq('100', 'all') is None
    assert not (await db.rebind_player_qq('100', 'name:Bad', '00123'))[0]
    ok, _ = await LadderService(db).register_player(
        '100', 'New', '生命', '战士', 1000, 100, 'op', qq_id='00123',
    )
    assert ok is False
