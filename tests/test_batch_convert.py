"""
紧凑格式「批量录入」的指令层测试：转换输出多行标签块（含当前得分），不写库、
不占冷却、不设精华、不保存待确认；复制转换文本作为标准格式再发才写库。
"""

import asyncio
from types import SimpleNamespace

import pytest

from astrbot_plugin_faith_ladder.commands.score import ScoreCommandsMixin
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.ladder_service import LadderService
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


class TestCompactConvert:
    async def test_convert_outputs_multiline_blocks_without_writing(self, host):
        event = _Event("批量录入 玩家1 铁剑 16 2 信仰点100")
        replies = await _run(host, event)
        text = replies[0]

        assert text == (
            "【玩家：玩家1】\n"
            "【获得道具：铁剑】\n"
            "【信仰点+100】\n"
            "【登神之路+16】\n"
            "【觐见之梯+2】\n"
            "【当前登神之路得分：1016】\n"
            "【当前觐见之梯得分：102】\n\n"
        )
        assert "尚未录入" not in text
        assert "确认" not in text

        # 不写库、不设冷却、不设精华、不留待确认状态
        player = await host.db_manager.get_player_by_name("g1", "玩家1")
        assert player.ladder_score == 1000
        assert player.faith_points == 0
        assert await host.db_manager.get_player_items("g1", "u1") == []
        assert host.cooldown_manager.get_remaining("100:batch", 600) == 0
        assert event.bot.essence_ids == []
        assert not hasattr(host, "_pending_batch_confirm")

    async def test_convert_multiple_lines_with_blank_line_between(self, host):
        event = _Event(
            "批量录入\n玩家1 道具1 16 2 信仰点100\n玩家2 道具2 18 2"
        )
        replies = await _run(host, event)
        text = replies[0]
        blocks = text.rstrip("\n").split("\n\n")
        assert len(blocks) == 2
        assert blocks[0].startswith("【玩家：玩家1】")
        assert "【信仰点+100】" in blocks[0]
        assert "【当前登神之路得分：1016】" in blocks[0]
        assert "【当前觐见之梯得分：102】" in blocks[0]
        assert blocks[1].startswith("【玩家：玩家2】")
        assert "【当前登神之路得分：1018】" in blocks[1]
        assert "【当前觐见之梯得分：102】" in blocks[1]
        assert text.endswith("\n\n")
        assert await _ladder_of(host) == 1000

    async def test_convert_missing_player_has_marker(self, host):
        replies = await _run(host, _Event("批量录入 无名 铁剑 16 2"))
        text = replies[0]
        assert "【玩家：无名】" in text
        assert "【未找到此玩家】" in text
        assert "【当前登神之路得分" not in text
        assert "【当前觐见之梯得分" not in text

    async def test_convert_negative_delta_shows_negative_current(self, host):
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 -16 -2"))
        text = replies[0]
        assert "【当前登神之路得分：984】" in text
        assert "【当前觐见之梯得分：98】" in text

    async def test_bad_line_reports_lineno(self, host):
        event = _Event(
            "批量录入\n玩家1 铁剑 16 2\n玩家2 铁剑 16"
        )
        replies = await _run(host, event)
        assert "解析失败" in replies[0]
        assert "第 2 行" in replies[0]

    async def test_convert_is_blocked_by_existing_batch_cooldown(self, host):
        host.cooldown_manager.set_cooldown("100:batch")
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        assert any("冷却中" in r for r in replies)


class TestStandardFormatAndReplay:
    async def test_standard_format_direct_and_marks_essence(self, host):
        bot = _Bot()
        event = _Event(
            "批量录入 【玩家：玩家1】\n【登神之路+5】",
            message_id="111",
            bot=bot,
        )
        replies = await _run(host, event)
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1005
        assert host.cooldown_manager.get_remaining("100:batch", 600) > 0
        assert bot.essence_ids == [111]

    async def test_convert_then_paste_writes_and_syncs(self, host):
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 16 2 信仰点100"))
        converted = replies[0]
        assert await _ladder_of(host) == 1000

        bot = _Bot()
        paste = _Event(f"批量录入\n{converted}", message_id="222", bot=bot)
        replies = await _run(host, paste)
        assert "结算完成" in replies[0]

        player = await host.db_manager.get_player_by_name("g1", "玩家1")
        assert player.ladder_score == 1016
        assert player.pilgrimage_score == 102
        assert player.faith_points == 100
        items = await host.db_manager.get_player_items("g1", "u1")
        assert [i["item_name"] for i in items] == ["铁剑"]
        assert bot.essence_ids == [222]

    async def test_convert_then_paste_missing_player_is_skipped(self, host):
        replies = await _run(host, _Event("批量录入 无名 铁剑 16 2"))
        converted = replies[0]
        assert "【未找到此玩家】" in converted

        replies = await _run(host, _Event(f"批量录入\n{converted}"))
        assert "不在本宇宙" in replies[0]
        assert "无名" in replies[0]
        assert await _ladder_of(host) == 1000

    async def test_bare_confirm_is_now_parsed_as_compact_and_errors(self, host):
        replies = await _run(host, _Event("批量录入 确认"))
        assert "解析失败" in replies[0]
        assert "第 1 行" in replies[0]
        assert await _ladder_of(host) == 1000


class TestGuards:
    async def test_permission_denied(self, host):
        host.perm_ok = False
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        assert replies[0] == PERMISSION_DENIED["god_only"]
        assert await _ladder_of(host) == 1000

    async def test_gate_blocked(self, host):
        host.gate_result = (True, "本群未启用")
        replies = await _run(host, _Event("批量录入 玩家1 铁剑 16 2"))
        assert replies == ["本群未启用"]
        assert await _ladder_of(host) == 1000

    async def test_concurrent_standard_submits_occupy_cooldown_once(self, host):
        # 同用户并发提交标准格式：锁保证只有一个通过冷却检查并写入
        e1 = _Event("批量录入 【玩家：玩家1】【登神之路+10】", message_id="201")
        e2 = _Event("批量录入 【玩家：玩家1】【登神之路+20】", message_id="202")
        r1, r2 = await asyncio.gather(_run(host, e1), _run(host, e2))
        combined = r1 + r2
        assert sum("结算完成" in t for t in combined) == 1
        assert await _ladder_of(host) == 1010

    async def test_essence_failure_does_not_break_settle(self, host):
        replies = await _run(
            host,
            _Event("批量录入 【玩家：玩家1】【登神之路+5】", bot=_Bot(fail=True)),
        )
        assert "结算完成" in replies[0]
        assert await _ladder_of(host) == 1005
