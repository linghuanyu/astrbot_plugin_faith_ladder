"""
诸神赞美：诸神列表里配了信仰的人，发出命中**自己信仰**的祷词时回复「赞美【<信仰>】」。

口径（实现见 commands/prayer.py 的 8.6 段）：
- 严格只认诸神列表（DB 白名单）——超管、群主/群管理员都拿不到
- 只认自己的信仰：无信仰不触发，祈祷别的信仰也不触发
- 不计分、不写 prayer_daily_hits、不限次数（与玩家的「每天一次」无关，玩家流程没动）
"""

import contextlib

from astrbot_plugin_faith_ladder.messages import GOD_PRAISE, STATUS_BLOCKED_MSG
from astrbot_plugin_faith_ladder.models import VALID_FAITHS

GROUP = "100"
GOD = "555"      # 诸神列表里的人
ADMIN = "999"    # 超管：不在诸神列表里
PLAYER_QQ = "556"

# 祷词直接用 schema 默认值（恰好 8 个汉字）
PRAYER_诞育 = "感孕众生衔育自然"
PRAYER_湮灭 = "于无中生于寂中灭"

CONFIG = {
    "admin_ids": [ADMIN],
    "prayer_trigger_groups": [GROUP],
    "prayer_text_诞育": [PRAYER_诞育],
    "prayer_text_湮灭": [PRAYER_湮灭],
}


class _Sender:
    def __init__(self):
        self.role = "member"


class _MessageObj:
    def __init__(self, group_id):
        self.sender = _Sender()
        self.group_id = group_id


class _Event:
    """祷词触发用的最小群消息事件（比 test_whitelist_flow 那份多一个 stop_event）。"""

    def __init__(self, sender_id, text, group_id=GROUP):
        self._sender_id = sender_id
        self.message_str = text
        self.message_obj = _MessageObj(group_id)
        self.stopped = False

    def get_sender_id(self):
        return self._sender_id

    def plain_result(self, text):
        return text

    def stop_event(self):
        self.stopped = True


@contextlib.asynccontextmanager
async def _plugin(**overrides):
    import astrbot_plugin_faith_ladder.main as m

    p = m.FaithLadderPlugin(m.Context(), {**CONFIG, **overrides})
    await p.initialize()
    try:
        yield p
    finally:
        await p.terminate()


async def _pray(plugin, event):
    """跑一次祷词监听，返回 (回复列表, event)。"""
    return [r async for r in plugin._prayer_message_impl(event)], event


async def _add_god(plugin, faith=None, qq=GOD):
    await plugin.db_manager.add_to_whitelist("user", qq, ADMIN, faith=faith)


async def _add_bound_player(plugin, qq, specific_faith="诞育", name="甲"):
    """建一个绑定到指定 QQ 的玩家记录，返回绑定后的 Player。"""
    db = plugin.db_manager
    await db.upsert_player(GROUP, f"name:{name}", name)
    await db.set_player_specific_faith(GROUP, f"name:{name}", specific_faith)
    await db.set_player_qq(GROUP, f"name:{name}", qq)
    await db.commit()
    return await db.get_player_by_qq(GROUP, qq)


async def _count_daily_hits(plugin):
    async with plugin.db_manager._db.execute("SELECT COUNT(*) FROM prayer_daily_hits") as cur:
        return (await cur.fetchone())[0]


class TestGodPraise:
    async def test_god_praying_own_faith_is_praised(self, stubbed_astrbot):
        async with _plugin() as p:
            await _add_god(p, faith="诞育")
            replies, event = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == [GOD_PRAISE.format(faith="诞育")]
            assert replies[0] == "赞美【诞育】"
            assert event.stopped is True, "不 stop_event 的话 AI 人格还会对同一条消息再回一次"

    async def test_god_praying_another_faith_is_silent(self, stubbed_astrbot):
        """只认自己的信仰：诞育的诸神祈祷湮灭，什么都不回。"""
        async with _plugin() as p:
            await _add_god(p, faith="诞育")
            replies, event = await _pray(p, _Event(GOD, PRAYER_湮灭))

            assert replies == []
            assert event.stopped is False

    async def test_god_without_faith_is_silent(self, stubbed_astrbot):
        """白名单允许留空信仰，这类「普通诸神」不触发。"""
        async with _plugin() as p:
            await _add_god(p, faith=None)
            replies, _ = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == []

    async def test_admin_without_whitelist_row_is_silent(self, stubbed_astrbot):
        """超管不等于诸神：他的信仰只存在诸神列表那一行里，不在列表就没有信仰。"""
        async with _plugin() as p:
            replies, _ = await _pray(p, _Event(ADMIN, PRAYER_诞育))

            assert replies == []

    async def test_unlimited_frequency(self, stubbed_astrbot):
        """不限次数：同一句连着发，每次都回（玩家那条路径是每天一次，两者无关）。"""
        async with _plugin() as p:
            await _add_god(p, faith="诞育")

            first, _ = await _pray(p, _Event(GOD, PRAYER_诞育))
            second, _ = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert first == second == ["赞美【诞育】"]

    async def test_praise_writes_nothing_to_db(self, stubbed_astrbot):
        """开着计分也不动分：祷词日记录一行都不该写（写了就会连带算分/算连续天数）。"""
        async with _plugin(prayer_score_enabled=True) as p:
            await _add_god(p, faith="诞育")
            await _pray(p, _Event(GOD, PRAYER_诞育))

            assert await _count_daily_hits(p) == 0


class TestBoundGodPrayer:
    """白名单 QQ 即使绑定了玩家，也只走诸神路径，不再回落到玩家祷词结算。"""

    async def test_bound_god_praying_own_faith_is_praised(self, stubbed_astrbot):
        async with _plugin(prayer_score_enabled=True) as p:
            await _add_god(p, faith="诞育")
            before = await _add_bound_player(p, GOD, specific_faith="诞育")

            replies, event = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == [GOD_PRAISE.format(faith="诞育")]
            assert event.stopped is True
            assert await _count_daily_hits(p) == 0
            after = await p.db_manager.get_player_by_qq(GROUP, GOD)
            assert (after.ladder_score, after.pilgrimage_score) == (
                before.ladder_score, before.pilgrimage_score
            )

    async def test_bound_god_praying_other_faith_does_not_fall_back_to_player(self, stubbed_astrbot):
        """回归：白名单 QQ 念其他信仰的祷词，即使绑定了玩家也不能按玩家结算。"""
        async with _plugin(prayer_score_enabled=True) as p:
            await _add_god(p, faith="诞育")
            before = await _add_bound_player(p, GOD, specific_faith="湮灭")

            replies, event = await _pray(p, _Event(GOD, PRAYER_湮灭))

            assert replies == []
            assert event.stopped is False
            assert await _count_daily_hits(p) == 0
            after = await p.db_manager.get_player_by_qq(GROUP, GOD)
            assert (after.ladder_score, after.pilgrimage_score) == (
                before.ladder_score, before.pilgrimage_score
            )

    async def test_bound_god_without_faith_does_not_fall_back_to_player(self, stubbed_astrbot):
        """白名单未配置信仰时，绑定玩家的白名单 QQ 同样不应触发玩家祷词。"""
        async with _plugin(prayer_score_enabled=True) as p:
            await _add_god(p, faith=None)
            before = await _add_bound_player(p, GOD, specific_faith="诞育")

            replies, event = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == []
            assert event.stopped is False
            assert await _count_daily_hits(p) == 0
            after = await p.db_manager.get_player_by_qq(GROUP, GOD)
            assert (after.ladder_score, after.pilgrimage_score) == (
                before.ladder_score, before.pilgrimage_score
            )

    async def test_bound_god_status_block_still_precedes_praise(self, stubbed_astrbot):
        """闸门状态阻断在 8.6 之前（既有口径）：绑定玩家的阻断=祷词会先拦下赞美。"""
        async with _plugin() as p:
            await _add_god(p, faith="诞育")
            player = await _add_bound_player(p, GOD, specific_faith="诞育")
            await p.db_manager.add_status(GROUP, player.player_id, "沉默", 1, "prayer")
            await p.db_manager.commit()

            replies, event = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == [STATUS_BLOCKED_MSG.format(status="沉默", action="祷词")]
            assert event.stopped is False


class TestGateAppliesToGods:
    """赞美在闸门之后，所以诸神一样受群访问控制与功能开关约束。"""

    async def test_feature_disabled_blocks_praise(self, stubbed_astrbot):
        async with _plugin(feature_prayer_enabled=False) as p:
            await _add_god(p, faith="诞育")
            replies, event = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == []
            assert event.stopped is True, "关闭态要阻止 AI 代答"

    async def test_group_not_in_trigger_list_is_silent(self, stubbed_astrbot):
        async with _plugin(prayer_trigger_groups=[]) as p:
            await _add_god(p, faith="诞育")
            replies, _ = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == []


class TestPlayerPathUnchanged:
    async def test_non_god_player_still_gets_prayer_reply(self, stubbed_astrbot):
        """没进诸神列表的普通玩家走原流程，拿到的绝不能是赞美。"""
        async with _plugin() as p:
            await p.db_manager.upsert_player(GROUP, "name:张三", "张三")
            await p.db_manager.set_player_specific_faith(GROUP, "name:张三", "诞育")
            await p.db_manager.set_player_qq(GROUP, "name:张三", PLAYER_QQ)
            await p.db_manager.commit()

            replies, event = await _pray(p, _Event(PLAYER_QQ, PRAYER_诞育))

            assert len(replies) == 1
            assert "赞美【" not in replies[0]
            assert event.stopped is True


class TestPrayerTextGuard:
    """祷词配重复或配空 = 那个信仰静默失效（构建缓存时会 warning）。
    这里钉住 schema 默认值，别再改出一条撞车或空白的祷词。
    """

    def test_all_faiths_have_unique_eight_char_prayer(self):
        from astrbot_plugin_faith_ladder.prayer_messages import PRAYER_TEXTS
        from astrbot_plugin_faith_ladder.text_utils import PRAYER_NORMALIZE_RE

        seen = {}
        for faith in VALID_FAITHS:
            prayers = PRAYER_TEXTS.get(faith) or []
            assert prayers, f"{faith} 没有祷词"
            for prayer in prayers:
                normalized = PRAYER_NORMALIZE_RE.sub("", prayer)
                assert len(normalized) == 8, f"{faith} 的祷词「{prayer}」不是 8 个汉字"
                assert normalized not in seen, (
                    f"祷词「{normalized}」同时配给了 {seen.get(normalized)} 与 {faith}，"
                    f"{faith} 会覆盖前者"
                )
                seen[normalized] = faith

    async def test_duplicate_prayer_only_later_faith_triggers(self, stubbed_astrbot, monkeypatch):
        """撞车时的实际行为：字典里靠后的信仰胜出，靠前的那个静默。"""
        import astrbot_plugin_faith_ladder.commands.prayer as prayer_mod
        from astrbot_plugin_faith_ladder.prayer_messages import PRAYER_TEXTS

        monkeypatch.setattr(
            prayer_mod, "PRAYER_TEXTS",
            {**PRAYER_TEXTS, "湮灭": [PRAYER_诞育]},
        )
        async with _plugin() as p:
            await _add_god(p, faith="诞育")
            replies, _ = await _pray(p, _Event(GOD, PRAYER_诞育))

            assert replies == [], "诞育（靠前）被湮灭（靠后）覆盖，不该触发"

    async def test_cache_build_warns_on_collision_and_empty(self, stubbed_astrbot, caplog, monkeypatch):
        """静默失效必须留痕：撞车与空祷词在建表时各告警一条，否则没人知道该信仰废了。"""
        import logging
        import astrbot_plugin_faith_ladder.commands.prayer as prayer_mod
        from astrbot_plugin_faith_ladder.prayer_messages import PRAYER_TEXTS

        monkeypatch.setattr(
            prayer_mod, "PRAYER_TEXTS",
            {**PRAYER_TEXTS, "湮灭": [PRAYER_诞育], "命运": []},
        )

        with caplog.at_level(logging.WARNING):
            async with _plugin():
                pass

        logged = [r.getMessage() for r in caplog.records]
        assert any("同时配给了" in m and "诞育" in m and "湮灭" in m for m in logged), logged
        assert any("命运 的祷词为空" in m for m in logged), logged


async def test_unbound_matching_card_cannot_pray(stubbed_astrbot):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    async with _plugin(prayer_score_enabled=True) as p:
        db = p.db_manager
        await db.upsert_player(GROUP, 'legacy', '甲')
        await db.set_player_specific_faith(GROUP, 'legacy', '诞育')
        event = _Event(PLAYER_QQ, PRAYER_诞育)
        event.bot = SimpleNamespace(get_group_member_info=AsyncMock(return_value={'card': '【欺诈】战士 甲'}))
        assert (await _pray(p, event))[0] == []
        assert not await _count_daily_hits(p)
        player = await db.get_player(GROUP, 'legacy')
        assert player.specific_faith == '诞育' and player.class_ is None


async def test_prayer_failure_and_concurrent_retry(stubbed_astrbot, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    import pytest

    async with _plugin(prayer_score_enabled=True) as p:
        db = p.db_manager
        await db.upsert_player(GROUP, 'legacy', '甲')
        await db.set_player_qq(GROUP, 'legacy', PLAYER_QQ)
        monkeypatch.setattr(p, '_resolve_prayer_delta_range', lambda _: (2, 2))
        args = (GROUP, PLAYER_QQ, '诞育', {'specific_faith': '诞育', 'class_': '战士'})
        with monkeypatch.context() as mp:
            mp.setattr(db, 'update_scores', AsyncMock(return_value=None))
            with pytest.raises(RuntimeError):
                await p._settle_prayer(*args)
        assert not await _count_daily_hits(p)
        before = await db.get_player(GROUP, PLAYER_QQ)
        assert before.specific_faith is None and before.class_ is None
        results = await asyncio.gather(p._settle_prayer(*args), p._settle_prayer(*args))
        assert sum(bool(r) for r in results) == 1
        after = await db.get_player(GROUP, PLAYER_QQ)
        assert after.pilgrimage_score == before.pilgrimage_score + 2
        assert (after.faith, after.specific_faith, after.class_) == ('生命', '诞育', '战士')
        assert await _count_daily_hits(p) == 1
