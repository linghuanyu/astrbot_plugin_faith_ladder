"""跨业务数据安全回归。"""
import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_faith_ladder.ladder_service import LadderService


async def register(db, name, qq):
    return (await LadderService(db).register_player(
        '100', name, '生命', '战士', 1000, 100, 'op', qq_id=qq,
    ))[0]


async def test_reuse_renamed_player(db_manager):
    db = db_manager
    assert await register(db, 'Old', '101')
    original = await db.get_player_by_name('100', 'Old')
    await db.add_item('100', original.player_id, 'Gem', 3)
    await db.commit()
    assert (await db.rename_player_by_name('100', 'Old', 'New'))[0]
    assert await register(db, 'Old', '102')
    assert (await db.get_player_by_name('100', 'New')).player_id == '101'
    assert (await db.get_player_by_name('100', 'Old')).player_id == '102'
    assert not await db.get_player_items('100', '102')
    async with db._db.execute('SELECT ladder_change, pilgrimage_change FROM score_history '
                              "WHERE player_id='102'") as cur:
        assert await cur.fetchall() == [(1000, 100)]
    ok, _ = await LadderService(db).add_score('100', '101', 'Old', 50, 0, 'admin')
    assert not ok and (await db.get_player('100', '101')).ladder_score == 1000
    assert (await db.get_player_items('100', '101'))[0]['quantity'] == 3


@pytest.mark.parametrize('name,qq', [('A', '102'), ('B', '101')])
async def test_concurrent_registration(db_manager, name, qq):
    results = await asyncio.gather(register(db_manager, 'A', '101'), register(db_manager, name, qq))
    assert sorted(results) == [False, True]
    assert len(await db_manager.get_all_players_in_group('100')) == 1


async def test_nested_rollback(db_manager):
    db = db_manager
    with pytest.raises(RuntimeError):
        async with db.transaction():
            await db.upsert_player('100', 'outer', 'A')
            with pytest.raises(ValueError):
                async with db.transaction():
                    await db.upsert_player('100', 'inner', 'B')
                    raise ValueError
            assert not await db.get_player('100', 'inner')
            assert await db.get_player('100', 'outer')
            raise RuntimeError
    assert not await db.get_all_players_in_group('100')


async def test_cross_group_commit_after_failure(db_manager, monkeypatch):
    db = db_manager
    await register(db, 'A', '101')
    original = db.add_item_capped

    async def fail_second(*args, **kwargs):
        if args[2] == 'Y':
            raise RuntimeError
        return await original(*args, **kwargs)

    monkeypatch.setattr(db, 'add_item_capped', fail_second)
    with pytest.raises(RuntimeError):
        await LadderService(db).give_items('100', 'A', [('X', 1), ('Y', 1)])
    await db.upsert_player('200', 'other', 'B')
    await db.close()
    await db.initialize()
    p = await db.get_player_by_name('100', 'A')
    assert not await db.get_player_items('100', p.player_id)


async def test_gift_failure_preserves_pending(db_manager, monkeypatch):
    db = db_manager
    await db.upsert_player('100', '101', 'A')
    await db.upsert_player('100', '102', 'B')
    await db.save_pending_gift('100', '102', '101', 'A', 'B', '{"item_name":"Gem","quantity":1}')
    monkeypatch.setattr(db, 'add_item_capped', AsyncMock(side_effect=RuntimeError))
    assert await LadderService(db).cleanup_expired_gifts(0) == 0
    assert await db.get_pending_gift('100', '102')


async def test_gate_read_only(stubbed_astrbot, db_manager):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    plugin = FaithLadderPlugin(Context(), {})
    plugin.db_manager = db_manager
    await register(db_manager, 'Sample', '101')
    p = await db_manager.get_player_by_name('100', 'Sample')
    await db_manager.set_player_specific_faith('100', p.player_id, '诞育')
    ev = SimpleNamespace(message_obj=SimpleNamespace(group_id='100'), get_sender_id=lambda: '102',
                         bot=SimpleNamespace(get_group_member_info=AsyncMock(return_value={'card': '【欺诈】 Sample'})))
    await plugin._gate(ev, 'query')
    after = await db_manager.get_player('100', p.player_id)
    assert (after.faith, after.specific_faith) == ('生命', '诞育')


async def test_non_group(stubbed_astrbot):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    plugin = FaithLadderPlugin(Context(), {})
    for group in (None, '', 0, 'None', '-1', 'bad', ' '):
        ev = SimpleNamespace(message_obj=SimpleNamespace(group_id=group), unified_msg_origin='private')
        assert await plugin._gate(ev, None) == (True, None)
    private = SimpleNamespace(message_obj=SimpleNamespace(group_id='100'),
                              is_private_chat=lambda: True, unified_msg_origin='private')
    assert await plugin._gate(private, 'query') == (True, None)
    assert not plugin._group_umos


async def seed_gift(db):
    await register(db, 'A', '101')
    await register(db, 'B', '102')
    await db.update_faith_points('100', '101', 100)
    await db.add_item('100', '101', 'Gem', 2, grade='C')
    svc = LadderService(db)
    assert (await svc.send_gift('100', '101', 'A', '102', 'B', 'Gem', 1)).ok
    return svc.gifts, (await db.get_pending_gift('100', '102'))['gift_id']


async def test_settle_once_and_stale_claim(db_manager):
    db = db_manager
    gifts, gid = await seed_gift(db)
    for pid in ['101', '102']:
        assert not await db.delete_player('100', pid)
    assert (await db.rename_player_by_name('100', 'A', 'New'))[0]
    assert (await db.get_pending_gift('100', '102'))['sender_name'] == 'New'
    results = await asyncio.gather(*(
        gifts.settle('100', '102', gid, action, max_age_seconds=0)
        for action in ['accept', 'reject', 'timeout']
    ))
    assert sorted(code for code, _ in results) == ['stale', 'stale', 'timeout']
    assert (await db.get_player_items('100', '101'))[0]['quantity'] == 2
    assert (await db.get_player('100', '101')).faith_points == 90
    assert (await gifts.send_gift('100', '101', 'New', '102', 'B', 'Gem', 1)).ok
    assert (await gifts.settle('100', '102', gid, 'reject'))[0] == 'stale'
    new = (await db.get_pending_gift('100', '102'))['gift_id']
    assert new != gid
    assert (await gifts.settle('100', '102', new, 'accept'))[0] == 'accept'
    assert await db.count_gift_accepts_today('100', '102') == 1
    assert (await db.get_player_items('100', '102'))[0]['quantity'] == 1


@pytest.mark.parametrize('failure', ['record_gift_accept', 'delete_pending_gift'])
async def test_settlement_failure_retry(db_manager, failure, monkeypatch):
    db = db_manager
    gifts, gid = await seed_gift(db)
    with monkeypatch.context() as mp:
        mp.setattr(db, failure, AsyncMock(return_value=False))
        with pytest.raises(RuntimeError):
            await gifts.settle('100', '102', gid, 'accept')
    await db.close()
    await db.initialize()
    assert not await db.get_player_items('100', '102')
    assert not await db.count_gift_accepts_today('100', '102')
    assert (await gifts.settle('100', '102', gid, 'accept'))[0] == 'accept'
    assert (await db.get_player('100', '101')).faith_points == 90


async def test_blocked_group_timeout_refunds(db_manager):
    """身份隔离群只冻结主动结算，超时退款必须放行，否则道具永久冻结。"""
    db = db_manager
    gifts, gid = await seed_gift(db)
    db._blocked_groups.add('100')
    # 未过期：主动结算被隔离拦截，pending 保留
    assert (await gifts.settle('100', '102', gid, 'accept'))[0] == 'stale'
    assert await db.get_pending_gift('100', '102')
    # 过期后：超时退款不走身份解析，必须放行
    await db._db.execute(
        "UPDATE pending_gifts SET created_at='2020-01-01 00:00:00' "
        "WHERE group_id='100' AND receiver_id='102'"
    )
    await db.commit()
    assert await LadderService(db).cleanup_expired_gifts(0) == 1
    assert not await db.get_pending_gift('100', '102')
    assert (await db.get_player_items('100', '101'))[0]['quantity'] == 2
    assert (await db.get_player('100', '101')).faith_points == 90


async def test_null_gift_id_settles_without_restart(db_manager):
    """旧版本/降级期间写入的 NULL gift_id 在当前进程内也要能结算。"""
    db = db_manager
    gifts, _ = await seed_gift(db)
    await db._db.execute(
        "UPDATE pending_gifts SET gift_id=NULL WHERE group_id='100' AND receiver_id='102'"
    )
    await db.commit()
    assert (await db.get_pending_gift('100', '102'))['gift_id'] is None
    assert (await gifts.settle('100', '102', None, 'accept'))[0] == 'accept'
    assert not await db.get_pending_gift('100', '102')
    assert (await db.get_player_items('100', '102'))[0]['quantity'] == 1


async def test_null_gift_id_backfilled_on_restart(db_manager):
    db = db_manager
    await seed_gift(db)
    await db._db.execute(
        "UPDATE pending_gifts SET gift_id=NULL WHERE group_id='100' AND receiver_id='102'"
    )
    await db.commit()
    await db.close()
    await db.initialize()
    gift = await db.get_pending_gift('100', '102')
    assert gift['gift_id']
    assert (await LadderService(db).gifts.settle('100', '102', gift['gift_id'], 'reject'))[0] == 'reject'


async def test_delete_leader_then_group(db_manager):
    db = db_manager
    await register(db, 'A', '101')
    await register(db, 'B', '102')
    await db.upsert_player('200', '101', 'A')
    await db.add_to_whitelist('user', '101', 'admin')
    slot = '2030-01-01'
    team, _ = await db.create_wish_team('100', 'Team', 3, '101', 'A', slot, '2029-12-29', 3)
    await db.join_wish_team(team, '100', '102', 'B', 2, 3, 3)
    await db.add_slot_bonus('100', slot, 1, 5)
    assert (await db.rename_player_by_name('100', 'A', 'New'))[0]
    assert (await db.get_player_active_wish_team('100', '101'))['leader_name'] == 'New'
    assert await db.delete_player('100', '101')
    assert (await db.get_player_active_wish_team('100', '102'))['leader_id'] == '102'
    assert await db.delete_all_players('100') == 1
    assert not await db.get_player_active_wish_team('100', '102')
    assert not await db.get_slot_bonus('100', slot)
    assert await db.get_player('200', '101') and await db.is_whitelisted('101')


async def test_cancel_and_commit_failure(db_manager, monkeypatch):
    db = db_manager
    entered = asyncio.Event()

    async def worker():
        async with db.transaction():
            await db.upsert_player('100', '101', 'A')
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(worker())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with monkeypatch.context() as mp:
        mp.setattr(db._db, 'commit', AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            async with db.transaction():
                await db.upsert_player('100', '102', 'B')
    await db.upsert_player('200', '103', 'C')
    assert not await db.get_all_players_in_group('100')


@pytest.mark.parametrize('kind', ['score', 'faith'])
async def test_history_failure_does_not_leak(db_manager, kind):
    db = db_manager
    await register(db, 'A', '101')
    await db._db.execute("CREATE TEMP TRIGGER fail_history BEFORE INSERT ON score_history "
                         "BEGIN SELECT RAISE(ABORT, 'history failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='history failure'):
        if kind == 'score':
            await db.update_scores('100', '101', 10, 10, 'op')
        else:
            await db.update_faith_points('100', '101', 10)
    await db.upsert_player('200', '102', 'Other')
    await db.close()
    await db.initialize()
    player = await db.get_player('100', '101')
    assert (player.ladder_score, player.pilgrimage_score, player.faith_points) == (1000, 100, 0)


async def test_query_at_uses_binding_and_rejects_conflicting_card(stubbed_astrbot, db_manager):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    plugin = FaithLadderPlugin(Context(), {})
    plugin.db_manager = db_manager
    plugin.ladder_service = LadderService(db_manager)
    await register(db_manager, 'Alice', '101')
    await register(db_manager, 'Bob', '102')
    plugin._check_perm = AsyncMock(return_value=True)
    plugin._get_at_user_id = AsyncMock(return_value='101')
    plugin._get_args = lambda *args: ''
    event = SimpleNamespace(message_obj=SimpleNamespace(group_id='100'), get_sender_id=lambda: '101',
                            plain_result=str, bot=SimpleNamespace(
                                get_group_member_info=AsyncMock(return_value={'card': 'Bob'})))
    result = [text async for text in plugin._query_impl(event)]
    assert 'Alice' in result[0] and 'Bob' not in result[0]
    player, error = await plugin._resolve_player_by_at('100', '103', event)
    assert not player and error and '绑定' in error


async def test_plugin_reload_preserves_binding(stubbed_astrbot):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    for first in (True, False):
        plugin = FaithLadderPlugin(Context(), {})
        try:
            await plugin.initialize()
            task = plugin._scheduler._gift_cleanup_task
            assert not task.done()
            if first:
                assert await register(plugin.db_manager, 'A', '101')
            assert (await plugin.db_manager.get_player_by_qq('100', '101')).player_id == '101'
        finally:
            await plugin.terminate()
        assert task.done() and plugin.db_manager._db is None


async def test_expired_pending_refund_survives_failed_send(db_manager):
    """过期退款先独立提交：新赠送失败不能连带回滚旧 pending 的退款。"""
    db = db_manager
    gifts, _ = await seed_gift(db)
    await db._db.execute(
        "UPDATE pending_gifts SET created_at='2020-01-01 00:00:00' "
        "WHERE group_id='100' AND receiver_id='102'"
    )
    await db.commit()
    await db.update_faith_points('100', '101', -90, require_sufficient=True)

    outcome = await gifts.send_gift('100', '101', 'A', '102', 'B', 'Gem', 1)
    assert not outcome.ok and outcome.code == 'insufficient_points'
    assert not await db.get_pending_gift('100', '102')
    assert (await db.get_player_items('100', '101'))[0]['quantity'] == 2
    assert (await db.get_player('100', '101')).faith_points == 0


async def test_bad_json_pending_does_not_block_cleanup(db_manager):
    db = db_manager
    await register(db, 'A', '101')
    await register(db, 'B', '102')
    await register(db, 'C', '103')
    await db._db.execute(
        "INSERT INTO pending_gifts(group_id, receiver_id, sender_id, sender_name, "
        "receiver_name, items_json, created_at, gift_id) VALUES "
        "('100','102','101','A','B','{bad json','2020-01-01 00:00:00','bad-gift')"
    )
    await db._db.execute(
        "INSERT INTO pending_gifts(group_id, receiver_id, sender_id, sender_name, "
        "receiver_name, items_json, created_at, gift_id) VALUES "
        "('100','103','101','A','C','{\"item_name\":\"Gem\",\"quantity\":1,\"grade\":\"C\"}',"
        "'2020-01-01 00:00:00','good-gift')"
    )
    await db.commit()

    assert await LadderService(db).cleanup_expired_gifts(0) == 1
    async with db._db.execute(
        "SELECT gift_id FROM pending_gifts WHERE group_id='100' AND receiver_id='102'"
    ) as cur:
        assert await cur.fetchone() == ('bad-gift',)
    assert not await db.get_pending_gift('100', '103')


async def test_bind_qq_requires_at(stubbed_astrbot, db_manager):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    plugin = FaithLadderPlugin(Context(), {})
    plugin.db_manager = db_manager
    plugin.ladder_service = LadderService(db_manager)
    await db_manager.upsert_player('100', 'unbound:1', '张三')
    plugin._check_perm = AsyncMock(return_value=True)
    plugin._get_at_user_id = AsyncMock(return_value=None)
    event = SimpleNamespace(
        message_obj=SimpleNamespace(group_id='100'), get_sender_id=lambda: '101',
        unified_msg_origin='aiocqhttp:GroupMessage:100', plain_result=str,
    )
    replies = [text async for text in plugin._bind_qq_impl(event)]
    assert replies and '绑定QQ @用户' in replies[0]


async def test_rebind_reports_whitelist_not_migrated(stubbed_astrbot, db_manager):
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    plugin = FaithLadderPlugin(Context(), {})
    plugin.db_manager = db_manager
    plugin.ladder_service = LadderService(db_manager)
    await register(db_manager, '张三', '101')
    await db_manager.add_to_whitelist('user', '101', 'admin')
    plugin._check_perm = AsyncMock(return_value=True)
    plugin._get_at_user_id = AsyncMock(return_value=None)
    plugin._get_args = lambda event, cmd: '张三 102'
    event = SimpleNamespace(
        message_obj=SimpleNamespace(group_id='100'), get_sender_id=lambda: '10001',
        unified_msg_origin='aiocqhttp:GroupMessage:100', plain_result=str,
    )
    replies = [text async for text in plugin._rebind_qq_impl(event)]
    assert any('已换绑' in text for text in replies)
    assert any('白名单' in text for text in replies)


async def test_group_decrease_removes_from_wish_team(stubbed_astrbot, db_manager):
    """退群通知即使没配 auto_whitelist_group，也要清理祈愿队伍。"""
    from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context
    from astrbot_plugin_faith_ladder.wish_service import WishService

    await register(db_manager, '甲', '10001')
    await register(db_manager, '乙', '10002')
    team_id, _ = await db_manager.create_wish_team(
        '100', '祈愿队', 2, '10001', '甲', '2030-01-01', '2029-12-29', 9,
    )
    await db_manager.join_wish_team(
        team_id, '100', '10002', '乙', slot_limit=1, status_days=3, keep_statuses=3,
    )

    plugin = FaithLadderPlugin(Context(), {})
    plugin.db_manager = db_manager
    plugin.ladder_service = LadderService(db_manager)
    plugin.wish_service = WishService(db_manager, lambda: {})
    event = SimpleNamespace(
        message_obj=SimpleNamespace(raw_message={
            'notice_type': 'group_decrease', 'group_id': '100', 'user_id': '10001',
        }),
        get_self_id=lambda: '999',
        unified_msg_origin='aiocqhttp:GroupMessage:100',
        plain_result=str,
    )
    await plugin._group_member_change_impl(event)
    team = await db_manager.get_player_active_wish_team('100', '10002')
    assert team and team['leader_id'] == '10002'
