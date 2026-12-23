"""
天梯/觐见分数变化后自动写回群名片（OneBot set_group_card）。

口径：不检测/不读取现有名片，直接用数据库中该玩家的最新记录拼出名片覆盖写入。
群名片同步发生在分数事务提交之后，任何发送失败都只记日志，不能影响积分与回复。
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot_plugin_faith_ladder import card_utils
from astrbot_plugin_faith_ladder.commands.admin import AdminCommandsMixin
from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.score import ScoreCommandsMixin
from astrbot_plugin_faith_ladder.commands.shared import (
    sync_group_card, sync_group_cards,
)
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.ladder_service import LadderService
from astrbot_plugin_faith_ladder.models import FAITH_TO_PATH, Player
from astrbot_plugin_faith_ladder.text_utils import extract_args

SPECIFIC_CLASSES_PATH = Path(__file__).resolve().parent.parent / "specific_classes.json"
GROUP = "100"


def _load_specific_classes():
    with open(SPECIFIC_CLASSES_PATH, encoding="utf-8") as f:
        data = json.load(f)
    mapping = {}
    for faith, classes in data.items():
        for basic_class, specific_name in classes.items():
            if basic_class == "祷词":
                continue
            mapping[specific_name] = (faith, FAITH_TO_PATH.get(faith), basic_class)
    return mapping


def _lookup():
    return card_utils.build_specific_class_lookup(_load_specific_classes())


def _player(**kwargs):
    defaults = dict(
        player_id="1001", group_id=GROUP, player_name="明眸",
        class_="猎人", faith="虚无", specific_faith="命运",
        ladder_score=1050, pilgrimage_score=120, qq_id="1001",
    )
    defaults.update(kwargs)
    return Player(**defaults)


class TestFormatGroupCard:
    def test_specific_class_is_preferred(self):
        card = card_utils.format_group_card(_player(), _lookup())
        assert card == "【命运】明眸 终末之笔 1050 120"

    def test_birth_faith_specific_class(self):
        player = _player(
            player_name="棉絮", class_="牧师", faith="生命",
            specific_faith="诞育", ladder_score=1000, pilgrimage_score=100,
        )
        assert card_utils.format_group_card(player, _lookup()) == "【诞育】棉絮 子嗣牧师 1000 100"

    def test_without_specific_faith_falls_back_to_faith_and_basic_class(self):
        player = _player(
            player_name="张三", class_="战士", faith="生命", specific_faith=None,
            ladder_score=1000, pilgrimage_score=100,
        )
        assert card_utils.format_group_card(player, _lookup()) == "【生命】张三 战士 1000 100"

    def test_without_class_omits_class_segment(self):
        player = _player(
            player_name="无职", class_=None, faith="生命", specific_faith=None,
            ladder_score=1000, pilgrimage_score=100,
        )
        assert card_utils.format_group_card(player, _lookup()) == "【生命】无职 1000 100"

    def test_without_faith_and_specific_faith_has_no_tag(self):
        player = _player(
            player_name="白板", class_="战士", faith=None, specific_faith=None,
            ladder_score=1000, pilgrimage_score=100,
        )
        assert card_utils.format_group_card(player, _lookup()) == "白板 战士 1000 100"

    def test_without_lookup_uses_basic_class(self):
        card = card_utils.format_group_card(_player(), None)
        assert card == "【命运】明眸 猎人 1050 120"

    def test_unknown_specific_class_falls_back_to_basic(self):
        """映射表里查不到 (信仰, 基础职业) 组合时退回基础职业。"""
        player = _player(class_="猎人", specific_faith="时间")
        limited_lookup = {("命运", "猎人"): "终末之笔"}
        assert card_utils.format_group_card(player, limited_lookup) == "【时间】明眸 猎人 1050 120"


class TestBuildSpecificClassLookup:
    def test_reverse_mapping(self):
        lookup = _lookup()
        assert lookup[("命运", "猎人")] == "终末之笔"
        assert lookup[("诞育", "牧师")] == "子嗣牧师"

    def test_malformed_entries_are_skipped(self):
        lookup = card_utils.build_specific_class_lookup({
            "好职业": ("生命", "生命", "战士"),
            "缺字段": ("生命", "战士"),
            "不是元组": "坏",
            "空名": ("", "生命", "战士"),
            "空基础": ("生命", "生命", ""),
            "空具体": None,
            "类型不对": (1, 2, 3),
        })
        assert lookup == {("生命", "战士"): "好职业"}


class _Bot:
    """假协议端：记录 call_action；get_group_member_info 被调用即失败。"""

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.member_info_called = False

    async def call_action(self, action, **params):
        if self.fail:
            raise RuntimeError("ActionFailed<retcode=1200>")
        self.calls.append((action, params))
        return {}

    async def get_group_member_info(self, *args, **kwargs):
        self.member_info_called = True
        raise AssertionError("同步名片不该读取现有名片（不应调用 get_group_member_info）")


class _Event:
    def __init__(self, bot=None, sender_id="999", group_id=GROUP,
                 text="", mentions=(), has_bot=True):
        self._sender_id = sender_id
        self.group_id = group_id
        self.message_str = text
        self.mentions = list(mentions)
        self.message_obj = SimpleNamespace(group_id=group_id, message_id="1")
        if has_bot:
            self.bot = bot or _Bot()
        self.results = []

    def get_sender_id(self):
        return self._sender_id

    def get_specific_id(self):
        return self._sender_id

    def get_messages(self):
        return []

    def plain_result(self, text):
        self.results.append(text)
        return text

    def chain_result(self, chain):
        return chain

    def stop_event(self):
        pass


class _Host(ConfigMixin, GateMixin, ScoreCommandsMixin):
    """驱动 sync_group_card / _add_score_impl / _settle_batch 的最小宿主。"""

    def __init__(self, db, config=None, specific_classes=None,
                 blocked_groups=()):
        self.db_manager = db
        self.ladder_service = LadderService(db)
        self.config = config or {}
        self.cooldown_manager = CooldownManager()
        self._specific_classes = (
            specific_classes if specific_classes is not None
            else _load_specific_classes()
        )
        self._blocked_groups = set(blocked_groups)
        self.perm_ok = True

    async def _gate(self, event, action=None):
        return False, None

    async def _check_perm(self, event):
        return self.perm_ok

    def _get_group_id(self, event):
        return event.group_id

    def _get_args(self, event, cmd_name):
        return extract_args(event.message_str, cmd_name, event.mentions)

    def _group_access_blocked(self, group_id):
        return str(group_id) in self._blocked_groups


class TestSyncGroupCard:
    async def test_calls_set_group_card_with_expected_params(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.commit()
        player = _player()
        bot = _Bot()
        host = _Host(db_manager, specific_classes=_load_specific_classes())

        await sync_group_card(host, _Event(bot), GROUP, player)

        assert len(bot.calls) == 1
        action, params = bot.calls[0]
        assert action == "set_group_card"
        assert params == {
            "group_id": 100,
            "user_id": 1001,
            "card": "【命运】明眸 终末之笔 1050 120",
        }
        assert bot.member_info_called is False

    async def test_no_specific_classes_falls_back_to_basic_class(self, db_manager):
        player = _player(class_="战士", specific_faith="命运")
        bot = _Bot()
        host = _Host(db_manager, specific_classes=None)
        host._specific_classes = None

        await sync_group_card(host, _Event(bot), GROUP, player)

        assert bot.calls[0][1]["card"] == "【命运】明眸 战士 1050 120"

    async def test_unbound_or_noncanonical_qq_is_skipped(self, db_manager):
        host = _Host(db_manager)
        for qq_id in (None, "", "all", "00123", " 1001"):
            bot = _Bot()
            await sync_group_card(
                host, _Event(bot), GROUP, _player(qq_id=qq_id)
            )
            assert bot.calls == [], qq_id

    async def test_missing_player_is_skipped(self, db_manager):
        bot = _Bot()
        await sync_group_card(_Host(db_manager), _Event(bot), GROUP, None)
        assert bot.calls == []

    async def test_event_without_bot_is_skipped(self, db_manager):
        event = _Event(has_bot=False)
        # 不应抛错
        await sync_group_card(_Host(db_manager), event, GROUP, _player())
        assert event.bot if hasattr(event, "bot") else True

    async def test_bot_without_call_action_is_skipped(self, db_manager):
        event = _Event(has_bot=False)
        event.bot = SimpleNamespace()
        await sync_group_card(_Host(db_manager), event, GROUP, _player())

    async def test_group_access_blocked_is_skipped(self, db_manager):
        bot = _Bot()
        host = _Host(db_manager, blocked_groups={GROUP})
        await sync_group_card(host, _Event(bot), GROUP, _player())
        assert bot.calls == []

    async def test_call_action_failure_does_not_raise(self, db_manager):
        host = _Host(db_manager)
        # 不抛异常即满足要求；同步失败只记日志
        await sync_group_card(host, _Event(_Bot(fail=True)), GROUP, _player())

    async def test_call_action_timeout_does_not_raise(self, db_manager, monkeypatch):
        import asyncio

        class _SlowBot(_Bot):
            async def call_action(self, action, **params):
                await asyncio.sleep(1)

        host = _Host(db_manager)
        # 缩短超时窗口，避免测试真的等 5 秒
        real_wait_for = asyncio.wait_for

        async def fast_wait_for(coro, timeout):
            return await real_wait_for(coro, timeout=0.01)

        monkeypatch.setattr(asyncio, "wait_for", fast_wait_for)
        await sync_group_card(host, _Event(_SlowBot()), GROUP, _player())


class TestAddScoreSyncsCard:
    async def test_add_score_success_calls_set_group_card(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.set_player_class(GROUP, "1001", "猎人", "虚无")
        await db_manager.set_player_specific_faith(GROUP, "1001", "命运")
        await db_manager.commit()

        bot = _Bot()
        host = _Host(db_manager, specific_classes=_load_specific_classes())
        event = _Event(bot, text="录入积分 明眸 50 20")
        replies = [r async for r in host._add_score_impl(event)]

        assert replies and "50" in replies[0]
        assert (await db_manager.get_player(GROUP, "1001")).ladder_score == 1050
        assert len(bot.calls) == 1
        action, params = bot.calls[0]
        assert action == "set_group_card"
        assert params["user_id"] == 1001
        assert params["card"] == "【命运】明眸 终末之笔 1050 120"
        assert bot.member_info_called is False

    async def test_call_action_error_does_not_break_reply(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.commit()

        host = _Host(db_manager)
        event = _Event(_Bot(fail=True), text="录入积分 明眸 30 0")
        replies = [r async for r in host._add_score_impl(event)]

        assert replies, "名片同步失败不能让指令没有回复"
        assert (await db_manager.get_player(GROUP, "1001")).ladder_score == 1030

    async def test_unbound_player_gets_no_set_group_card(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.commit()

        bot = _Bot()
        host = _Host(db_manager)
        event = _Event(bot, text="录入积分 明眸 30 0")
        replies = [r async for r in host._add_score_impl(event)]

        assert replies
        assert bot.calls == []


class TestSyncGroupCardsBatch:
    async def test_same_player_id_is_synced_once_with_latest_snapshot(self, db_manager):
        bot = _Bot()
        host = _Host(db_manager, specific_classes=_load_specific_classes())
        first = _player(ladder_score=1010)
        latest = _player(ladder_score=1020)

        await sync_group_cards(host, _Event(bot), GROUP, [first, latest])

        assert len(bot.calls) == 1
        assert bot.calls[0][1]["card"] == "【命运】明眸 终末之笔 1020 120"

    async def test_batch_settle_dedupes_duplicate_player(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.set_player_class(GROUP, "1001", "猎人", "虚无")
        await db_manager.set_player_specific_faith(GROUP, "1001", "命运")
        await db_manager.commit()

        bot = _Bot()
        host = _Host(db_manager, specific_classes=_load_specific_classes())
        parsed = [
            {"name": "明眸", "ladder_delta": 10, "pilgrimage_delta": 0},
            {"name": "明眸", "ladder_delta": 5, "pilgrimage_delta": 20},
        ]
        reply = await host._settle_batch(
            _Event(bot), GROUP, "999", "999:batch", parsed
        )

        assert "结算完成" in reply
        player = await db_manager.get_player(GROUP, "1001")
        assert (player.ladder_score, player.pilgrimage_score) == (1015, 120)
        assert len(bot.calls) == 1, "同一 player_id 只同步一次"
        assert bot.calls[0][1]["card"] == "【命运】明眸 终末之笔 1015 120"

    async def test_batch_only_syncs_players_with_changed_scores(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.upsert_player(GROUP, "1002", "无变化")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.set_player_qq(GROUP, "1002", "1002")
        await db_manager.commit()

        bot = _Bot()
        host = _Host(db_manager, specific_classes=_load_specific_classes())
        parsed = [
            {"name": "明眸", "ladder_delta": 10, "pilgrimage_delta": 0},
            {"name": "无变化", "ladder_delta": 0, "pilgrimage_delta": 0},
        ]
        await host._settle_batch(_Event(bot), GROUP, "999", "999:batch", parsed)

        assert [params["user_id"] for _, params in bot.calls] == [1001]


class _AdminCardHost(ConfigMixin, GateMixin, AdminCommandsMixin):
    def __init__(self, db, config=None):
        self.db_manager = db
        self.ladder_service = LadderService(db)
        self.config = config or {}
        self._specific_classes = _load_specific_classes()

    async def _gate(self, event, action=None):
        return False, None

    async def _check_perm(self, event):
        return True

    def _is_super_admin(self, event):
        return True

    def _get_group_id(self, event):
        return event.group_id

    def _get_args(self, event, cmd_name):
        return extract_args(event.message_str, cmd_name, event.mentions)


class TestResetAllCardSync:
    async def test_only_changed_and_bound_players_are_synced(self, db_manager):
        # 有变化 + 已绑定：应同步
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.set_player_class(GROUP, "1001", "猎人", "虚无")
        await db_manager.set_player_specific_faith(GROUP, "1001", "命运")
        # 分数本来就是初始值：不同步
        await db_manager.upsert_player(GROUP, "1002", "未变")
        await db_manager.set_player_qq(GROUP, "1002", "1002")
        # 有变化但未绑定 QQ：不同步
        await db_manager.upsert_player(GROUP, "1003", "无QQ")
        await db_manager.update_scores(GROUP, "1001", 50, 20, "op")
        await db_manager.update_scores(GROUP, "1003", 300, 0, "op")
        await db_manager.commit()

        # 用 100 作为群号：set_group_card 要求可 int 化的群号
        bot = _Bot()
        host = _AdminCardHost(db_manager)
        event = _Event(bot, text="天梯榜管理 全部重置 确认")
        replies = [r async for r in host._admin_impl(event)]

        assert replies and "已重置" in replies[0]
        assert [params["user_id"] for _, params in bot.calls] == [1001]
        assert bot.calls[0][1]["card"] == "【命运】明眸 终末之笔 1000 100"
        assert (await db_manager.get_player(GROUP, "1001")).ladder_score == 1000
        assert (await db_manager.get_player(GROUP, "1003")).ladder_score == 1000

    async def test_reset_single_player_syncs_card(self, db_manager):
        await db_manager.upsert_player(GROUP, "1001", "明眸")
        await db_manager.set_player_qq(GROUP, "1001", "1001")
        await db_manager.update_scores(GROUP, "1001", 50, 20, "op")
        await db_manager.commit()

        bot = _Bot()
        host = _AdminCardHost(db_manager)
        event = _Event(bot, text="天梯榜管理 重置 明眸")
        replies = [r async for r in host._admin_impl(event)]

        assert replies and "已重置" in replies[0]
        assert len(bot.calls) == 1
        assert bot.calls[0][1]["card"] == "明眸 1000 100"
