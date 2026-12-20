"""
紧凑格式「批量录入」的两段式指令层测试：先预览转换结果，再发确认才写库。

跑法沿用 tests/test_lottery_commands.py：只组合需要的 mixin + 假 event，
真实走 LadderService 与临时 SQLite 库。
"""

import asyncio
from types import SimpleNamespace

import pytest

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.score import ScoreCommandsMixin
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.ladder_service import LadderService
from astrbot_plugin_faith_ladder.messages import BATCH_CONFIRM_EXPIRED
from astrbot_plugin_faith_ladder.messages import PERMISSION_DENIED
from astrbot_plugin_faith_ladder.text_utils import extract_args


class _Bot:
    def __init__(self, fail=False):
        self.fail = fail
        self.essence_ids = []

    async def set_essence_msg(self, message_id):
        if self.fail:
            raise RuntimeError("no permission")
        self.essence_ids.append(int(message_id))


class _Event:
    def __init__(self, text, sender="100", group="g1", message_id="1001", bot=None):
        self.message_str = text
        self._sender = sender
        self.group_id = group
        self.message_obj = SimpleNamespace(group_id=group, message_id=message_id)
        self.bot = bot or _Bot()
        self.results = []
        self.stopped = False

    def get_sender_id(self):
        return self._sender

    def get_messages(self):
        return []

    def plain_result(self, text):
        self.results.append(text)
        return text

    def stop_event(self):
        self.stopped = True


class _Host(ScoreCommandsMixin):
    """只装配批量录入需要的依赖；闸门/权限用可切换的替身。"""

    def __init__(self, db):
        self.db_manager = db
        self.ladder_service = LadderService(db)
        self.cooldown_manager = CooldownManager()
        self.config = {}
        self.perm_ok = True
        self.gate_result = (False, None)

    async def _gate(self, event, action=None):
        return self.gate_result

    async def _check_perm(self, event):
        return self.perm_ok

    def _get_group_id(self, event):
        return event.group_id

    def _get_args(self, event, cmd_name):
        return extract_args(event.message_str, cmd_name)

    def _stop_event_quietly(self, event):
        event.stop_event()


async def _run(host, event):
    return [r async for r in host._batch_add_score_impl(event)]


@pytest.fixture
async def host(db_manager):
    await db_manager.upsert_player("g1", "u1", "玩家1")
    await db_manager.upsert_player("g1", "u2", "玩家2")
    return _Host(db_manager)


async def _ladder_of(host, name="玩家1"):
    player = await host.db_manager.get_player_by_name("g1", name)
    return player.ladder_score


class TestPreviewFlow:
    async def test_preview_converts_without_writing(self, host):
        event = _Event("批量录入 玩家1 铁剑 16 2 信仰点100")
        replies = await _run(host, event)
        text = replies[0]

        assert "尚未录入" in text
        assert "【玩家：玩家1】【获得道具：铁剑】【登神之路+16】【觐见之梯+2】【信仰点+100】" in text
        assert "批量录入 确认" in text
        assert "300" in text

        # 不写库、不设冷却、不设精华
        player = await host.db_manager.get_player_by_name("g1", "玩家1")
        assert player.ladder_score == 1000
        assert player.faith_points == 0
        assert await host.db_manager.get_player_items("g1", "u1") == []
        assert host.cooldown_manager.get_remaining("100:batch", 600) == 0
        assert event.bot.essence_ids == []

    async def test_preview_multiple_lines(self, host):
        event = _Event(
            "批量录入\n玩家1 道具1 16 2 信仰点100\n玩家2 道具2 18 2"
        )
        replies = await _run(host, event)
        text = replies[0]
        assert "2 人" in text
        assert "【玩家：玩家1】" in text and "【玩家：玩家2】" in text
        assert "【信仰点+100】" in text
        assert await _ladder_of(host) == 1000

    async def test_bad_line_reports_lineno_and_keeps_no_pending(self, host):
        event = _Event(
            "批量录入\n玩家1 铁剑 16 2\n玩家2 铁剑 16"
        )
        replies = await _run(host, event)
        assert "解析失败" in replies[0]
        assert "第 2 行" in replies[0]
        assert host._batch_pending_store() == {}

    async def test_preview_is_blocked_by_existing_batch_cooldown(self, host):
        host.cooldown_manager.set_cooldown("100:batch")
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        assert any("冷却中" in r for r in replies)
        assert host._batch_pending_store() == {}


class TestConfirmFlow:
    async def test_confirm_applies_and_marks_original_message(self, host):
        preview = _Event("批量录入 玩家1 铁剑 16 2 信仰点100", message_id="111")
        await _run(host, preview)
        assert preview.bot.essence_ids == []

        confirm_bot = _Bot()
        confirm = _Event("批量录入 确认", message_id="222", bot=confirm_bot)
        replies = await _run(host, confirm)

        assert "结算完成" in replies[0]
        assert "玩家1" in replies[0]
        player = await host.db_manager.get_player_by_name("g1", "玩家1")
        assert player.ladder_score == 1016
        assert player.pilgrimage_score == 102
        assert player.faith_points == 100
        items = await host.db_manager.get_player_items("g1", "u1")
        assert [i["item_name"] for i in items] == ["铁剑"]
        assert host.cooldown_manager.get_remaining("100:batch", 600) > 0
        assert confirm_bot.essence_ids == [111], "精华应标记原紧凑录入消息，不是确认消息"
        assert host._batch_pending_store() == {}

    async def test_confirm_only_once_second_says_none(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        first = await _run(host, _Event("批量录入 确认"))
        assert "结算完成" in first[0]

        second = await _run(host, _Event("批量录入 确认"))
        assert "没有待确认" in second[0]
        player = await host.db_manager.get_player_by_name("g1", "玩家1")
        assert player.ladder_score == 1016, "第二次确认不能重复结算"

    async def test_concurrent_confirm_only_settles_once(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        e1 = _Event("批量录入 确认", message_id="201")
        e2 = _Event("批量录入 确认", message_id="202")
        r1, r2 = await asyncio.gather(_run(host, e1), _run(host, e2))
        combined = r1 + r2
        assert sum("结算完成" in t for t in combined) == 1
        assert sum("没有待确认" in t for t in combined) == 1
        assert await _ladder_of(host) == 1016

    async def test_confirm_without_preview(self, host):
        replies = await _run(host, _Event("批量录入 确认"))
        assert "没有待确认" in replies[0]
        assert await _ladder_of(host) == 1000
        assert host.cooldown_manager.get_remaining("100:batch", 600) == 0

    async def test_empty_usage_does_not_clear_pending(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        usage = await _run(host, _Event("批量录入"))
        assert "用法" in usage[0]
        replies = await _run(host, _Event("批量录入 确认"))
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1016

    async def test_expired_preview_is_not_applied(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        pending = host._batch_pending_store()[("g1", "100")]
        pending["created_at"] -= constants.BATCH_CONFIRM_TIMEOUT_SECONDS + 1

        replies = await _run(host, _Event("批量录入 确认"))
        assert "已过期" in replies[0]
        assert str(constants.BATCH_CONFIRM_TIMEOUT_SECONDS) in replies[0]
        assert await _ladder_of(host) == 1000
        assert host._batch_pending_store() == {}
        assert host.cooldown_manager.get_remaining("100:batch", 600) == 0
        assert BATCH_CONFIRM_EXPIRED.format(seconds=constants.BATCH_CONFIRM_TIMEOUT_SECONDS) in replies[0]

    async def test_new_preview_replaces_old_one(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 10 0"))
        await _run(host, _Event("批量录入 玩家1 铁剑 20 0"))
        replies = await _run(host, _Event("批量录入 确认"))
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1020

    async def test_new_invalid_input_clears_old_pending(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 10 0"))
        bad = await _run(host, _Event("批量录入 玩家1 铁剑 16"))
        assert "解析失败" in bad[0]
        replies = await _run(host, _Event("批量录入 确认"))
        assert "没有待确认" in replies[0]
        assert await _ladder_of(host) == 1000

    async def test_standard_format_direct_and_clears_pending(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 10 0"))
        standard = await _run(
            host, _Event("批量录入 【玩家：玩家1】【登神之路+5】")
        )
        assert "结算完成" in standard[0]
        assert await _ladder_of(host) == 1005

        confirm = await _run(host, _Event("批量录入 确认"))
        assert "没有待确认" in confirm[0]
        assert await _ladder_of(host) == 1005

    async def test_other_user_or_group_cannot_confirm(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        other_user = await _run(host, _Event("批量录入 确认", sender="200"))
        assert "没有待确认" in other_user[0]
        other_group = await _run(host, _Event("批量录入 确认", group="g2"))
        assert "没有待确认" in other_group[0]
        assert await _ladder_of(host) == 1000

        # 原发起人仍能确认
        own = await _run(host, _Event("批量录入 确认"))
        assert "结算完成" in own[0]
        assert await _ladder_of(host) == 1016

    async def test_alias_confirm_works(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        replies = await _run(host, _Event("batch 确认"))
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1016

    async def test_permission_revoked_between_preview_and_confirm(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        host.perm_ok = False
        denied = await _run(host, _Event("批量录入 确认"))
        assert denied[0] == PERMISSION_DENIED["god_only"]
        assert await _ladder_of(host) == 1000

        host.perm_ok = True
        ok = await _run(host, _Event("批量录入 确认"))
        assert "结算完成" in ok[0]
        assert await _ladder_of(host) == 1016

    async def test_gate_blocked_between_preview_and_confirm(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        host.gate_result = (True, "本群未启用")
        blocked = await _run(host, _Event("批量录入 确认"))
        assert blocked == ["本群未启用"]
        assert await _ladder_of(host) == 1000

    async def test_essence_failure_does_not_break_confirm(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        replies = await _run(
            host, _Event("批量录入 确认", bot=_Bot(fail=True))
        )
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1016

    async def test_confirm_skips_missing_player(self, host):
        await _run(host, _Event("批量录入 玩家1 铁剑 10 5\nMissing 铁剑 20 3"))
        replies = await _run(host, _Event("批量录入 确认"))
        assert "不在本宇宙" in replies[0]
        assert "Missing" in replies[0]
        assert await _ladder_of(host) == 1010
