"""
@ 玩家作为指令目标：设置职业/立誓/弃誓/录入积分/状态/储物管理/赠送/查询储物空间/天梯榜管理。

`_get_args` 会把 @ 文本整段剥掉，@ 后剩余 token 比按玩家名写法少一个目标名；
这里既验证 @ 路径能正确解析目标与剩余参数，也验证原有的按玩家名写法没被改坏。
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot_plugin_faith_ladder import card_utils
from astrbot_plugin_faith_ladder.commands.admin import AdminCommandsMixin
from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin
from astrbot_plugin_faith_ladder.commands.inventory import InventoryCommandsMixin
from astrbot_plugin_faith_ladder.commands.player import PlayerCommandsMixin
from astrbot_plugin_faith_ladder.commands.query import QueryCommandsMixin
from astrbot_plugin_faith_ladder.commands.score import ScoreCommandsMixin
from astrbot_plugin_faith_ladder.commands.shared import resolve_at_target
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.item_utils import parse_item_args
from astrbot_plugin_faith_ladder.ladder_service import LadderService
from astrbot_plugin_faith_ladder.messages import AT_TARGET_UNRESOLVED, PLAYER_NOT_FOUND
from astrbot_plugin_faith_ladder.models import FAITH_TO_PATH

SPECIFIC_CLASSES_PATH = Path(__file__).resolve().parent.parent / "specific_classes.json"
GROUP = "100"
ADMIN_QQ = "999"
BOB_QQ = "222"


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


class _Event:
    """最小事件：@ 目标由 at_user_id 指定（等价于 main.py 解析出的 @ QQ）。"""

    def __init__(self, text="", at_user_id=None, sender_id=ADMIN_QQ,
                 group_id=GROUP, args=None):
        self.message_str = text
        self.at_user_id = at_user_id
        self._sender_id = sender_id
        self.group_id = group_id
        self.args = args if args is not None else text
        self.stopped = False
        self.bot = SimpleNamespace()

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return "1"

    def get_messages(self):
        return []

    def plain_result(self, text):
        return text

    def chain_result(self, chain):
        return chain

    def stop_event(self):
        self.stopped = True


class _Host(ConfigMixin, GateMixin, PlayerCommandsMixin, ScoreCommandsMixin,
            InventoryCommandsMixin, GiftCommandsMixin, QueryCommandsMixin,
            AdminCommandsMixin):
    """把被测指令需要的 mixin 组合起来，钩子用最小实现。"""

    def __init__(self, db_manager, config=None):
        self.db_manager = db_manager
        self.ladder_service = LadderService(db_manager)
        self.config = config or {"inventory_capacity": 50}
        self.cooldown_manager = CooldownManager()
        self._specific_classes = _load_specific_classes()
        self._sorted_specific_classes = sorted(
            self._specific_classes.items(), key=lambda x: len(x[0]), reverse=True
        )
        self._specific_class_prefixes = card_utils.build_specific_class_prefix_index(
            self._sorted_specific_classes
        )
        self.perm_ok = True
        self.is_admin = True
        self.self_player = None
        self.forward_ok = False

    async def _gate(self, event, action=None):
        return False, None

    async def _check_perm(self, event):
        return self.perm_ok

    def _is_super_admin(self, event):
        return self.is_admin

    def _get_group_id(self, event):
        return event.group_id

    def _get_args(self, event, cmd_name):
        # 真实 _get_args 会剥掉 @ 文本，这里由 event.args 直接模拟剥离后的结果
        return event.args

    def _mention_texts(self, event):
        return []

    async def _get_at_user_id(self, event):
        return event.at_user_id

    async def _resolve_player_by_at(self, group_id, at_user_id, event):
        player = await self.db_manager.get_player_by_qq(group_id, str(at_user_id))
        if player:
            return player, None
        return None, None

    async def _resolve_self_player(self, event):
        if self.self_player is not None:
            return self.self_player
        return await self.db_manager.get_player_by_qq(GROUP, str(event.get_sender_id()))

    def _parse_item_args(self, text):
        return parse_item_args(text)

    async def _get_god_faith(self, qq_id):
        return None

    def _get_faith_message(self, faith, action, **kwargs):
        return None

    async def _send_forward_text(self, event, group_id, nickname, text):
        return self.forward_ok

    def _parse_card_info(self, card):
        return card_utils.parse_card_info(
            card, self._sorted_specific_classes, self._specific_class_prefixes
        )


async def _seed(db, name, qq=None, class_="战士", faith="生命",
                specific_faith=None, ladder=1000, pilgrimage=100):
    player_id = qq or f"name:{name}"
    await db.upsert_player(GROUP, player_id, name)
    if qq:
        await db.set_player_qq(GROUP, player_id, qq)
    if class_ or faith:
        await db.set_player_class(GROUP, player_id, class_, faith)
    if specific_faith:
        await db.set_player_specific_faith(GROUP, player_id, specific_faith)
    if ladder != 1000 or pilgrimage != 100:
        await db.update_scores(
            GROUP, player_id, ladder - 1000, pilgrimage - 100, "seed"
        )
    await db.commit()
    return await db.get_player(GROUP, player_id)


@pytest.fixture
async def host(db_manager):
    return _Host(db_manager)


async def _run(impl_name, host, event):
    impl = getattr(host, impl_name)
    return [r async for r in impl(event)]


class TestResolveAtTargetHelper:
    class _NoAtHost:
        pass

    class _AtHost:
        def __init__(self, db, at_id):
            self.db_manager = db
            self._at_id = at_id

        async def _get_at_user_id(self, event):
            return self._at_id

    async def test_host_without_get_at_returns_not_at(self, db_manager):
        has_at, player, err = await resolve_at_target(
            self._NoAtHost(), _Event(), GROUP
        )
        assert (has_at, player, err) == (False, None, None)

    async def test_no_at_returns_not_at(self, db_manager):
        host = self._AtHost(db_manager, None)
        assert await resolve_at_target(host, _Event(), GROUP) == (False, None, None)

    async def test_falls_back_to_db_when_host_lacks_resolver(self, db_manager):
        await _seed(db_manager, "Bob", qq=BOB_QQ)
        host = self._AtHost(db_manager, BOB_QQ)
        has_at, player, err = await resolve_at_target(host, _Event(), GROUP)
        assert has_at is True and err is None
        assert player.player_name == "Bob"

    async def test_unresolved_returns_constant(self, db_manager):
        host = self._AtHost(db_manager, "333")
        has_at, player, err = await resolve_at_target(host, _Event(), GROUP)
        assert has_at is True and player is None
        assert err == AT_TARGET_UNRESOLVED


class TestSetClassAtTarget:
    async def test_set_class_at(self, host, db_manager):
        await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_set_class_impl", host,
            _Event(args="法师", at_user_id=BOB_QQ, text="设置职业 @Bob 法师"),
        )
        assert replies and "法师" in replies[0]
        assert (await db_manager.get_player(GROUP, BOB_QQ)).class_ == "法师"

    async def test_set_class_at_unresolved(self, host):
        replies = await _run(
            "_set_class_impl", host,
            _Event(args="法师", at_user_id="333", text="设置职业 @未知 法师"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_set_class_by_name_still_works(self, host, db_manager):
        await _seed(db_manager, "张三")
        replies = await _run(
            "_set_class_impl", host,
            _Event(args="张三 法师", text="设置职业 张三 法师"),
        )
        assert replies and "法师" in replies[0]
        player = await db_manager.get_player_by_name(GROUP, "张三")
        assert player.class_ == "法师"


class TestOathAtTarget:
    async def test_take_oath_at(self, host, db_manager):
        await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_take_oath_impl", host,
            _Event(args="存在", at_user_id=BOB_QQ, text="立誓 @Bob 存在"),
        )
        assert replies and "存在" in replies[0]
        assert (await db_manager.get_player(GROUP, BOB_QQ)).faith == "存在"

    async def test_take_oath_at_unresolved(self, host):
        replies = await _run(
            "_take_oath_impl", host,
            _Event(args="存在", at_user_id="333", text="立誓 @未知 存在"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_take_oath_by_name_still_works(self, host, db_manager):
        await _seed(db_manager, "张三", faith="生命")
        replies = await _run(
            "_take_oath_impl", host,
            _Event(args="张三 存在", text="立誓 张三 存在"),
        )
        assert replies and "存在" in replies[0]
        assert (await db_manager.get_player_by_name(GROUP, "张三")).faith == "存在"

    async def test_abandon_oath_at(self, host, db_manager):
        player = await _seed(db_manager, "Bob", qq=BOB_QQ, faith="生命")
        replies = await _run(
            "_abandon_oath_impl", host,
            _Event(args="", at_user_id=BOB_QQ, text="弃誓 @Bob"),
        )
        assert replies and player.player_name in replies[0]
        assert (await db_manager.get_player(GROUP, BOB_QQ)).oathbreaker is True

    async def test_abandon_oath_at_with_new_faith(self, host, db_manager):
        await _seed(db_manager, "Bob", qq=BOB_QQ, faith="生命")
        replies = await _run(
            "_abandon_oath_impl", host,
            _Event(args="文明", at_user_id=BOB_QQ, text="弃誓 @Bob 文明"),
        )
        assert replies and "文明" in replies[0]
        player = await db_manager.get_player(GROUP, BOB_QQ)
        assert player.oathbreaker is True and player.faith == "文明"

    async def test_abandon_oath_at_unresolved(self, host):
        replies = await _run(
            "_abandon_oath_impl", host,
            _Event(args="", at_user_id="333", text="弃誓 @未知"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_abandon_oath_by_name_still_works(self, host, db_manager):
        await _seed(db_manager, "张三", faith="生命")
        replies = await _run(
            "_abandon_oath_impl", host,
            _Event(args="张三", text="弃誓 张三"),
        )
        assert replies and "张三" in replies[0]
        assert (await db_manager.get_player_by_name(GROUP, "张三")).oathbreaker is True


class TestAddScoreAtTarget:
    async def test_add_score_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_add_score_impl", host,
            _Event(args="50 20", at_user_id=BOB_QQ, text="录入积分 @Bob 50 20"),
        )
        assert replies and "50" in replies[0]
        player = await db_manager.get_player(GROUP, bob.player_id)
        assert (player.ladder_score, player.pilgrimage_score) == (1050, 120)
        assert "Bob" in replies[0]

    async def test_add_score_at_unresolved(self, host):
        replies = await _run(
            "_add_score_impl", host,
            _Event(args="50 20", at_user_id="333", text="录入积分 @未知 50 20"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_add_score_by_name_still_works(self, host, db_manager):
        player = await _seed(db_manager, "张三")
        replies = await _run(
            "_add_score_impl", host,
            _Event(args="张三 50 20", text="录入积分 张三 50 20"),
        )
        assert replies and "50" in replies[0]
        assert (await db_manager.get_player(GROUP, player.player_id)).ladder_score == 1050


class TestStatusAtTarget:
    async def test_add_status_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_add_status_impl", host,
            _Event(args="沉默 3", at_user_id=BOB_QQ, text="添加状态 @Bob 沉默 3"),
        )
        assert replies and "沉默" in replies[0]
        statuses = await db_manager.get_player_statuses(GROUP, bob.player_id)
        assert [s["status_name"] for s in statuses] == ["沉默"]

    async def test_remove_status_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_status(GROUP, bob.player_id, "沉默", 3)
        await db_manager.commit()
        replies = await _run(
            "_remove_status_impl", host,
            _Event(args="沉默", at_user_id=BOB_QQ, text="移除状态 @Bob 沉默"),
        )
        assert replies and "沉默" in replies[0]
        assert await db_manager.get_player_statuses(GROUP, bob.player_id) == []

    async def test_clear_status_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_status(GROUP, bob.player_id, "沉默", 3)
        await db_manager.commit()
        replies = await _run(
            "_clear_status_impl", host,
            _Event(args="", at_user_id=BOB_QQ, text="清除状态 @Bob"),
        )
        assert replies and "清除" in replies[0]
        assert await db_manager.get_player_statuses(GROUP, bob.player_id) == []

    async def test_rename_status_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_status(GROUP, bob.player_id, "虚弱", 3)
        await db_manager.commit()
        replies = await _run(
            "_rename_status_impl", host,
            _Event(args="虚弱 强健", at_user_id=BOB_QQ, text="重命名状态 @Bob 虚弱 强健"),
        )
        assert replies and "强健" in replies[0]
        statuses = await db_manager.get_player_statuses(GROUP, bob.player_id)
        assert [s["status_name"] for s in statuses] == ["强健"]

    async def test_status_at_unresolved(self, host):
        replies = await _run(
            "_add_status_impl", host,
            _Event(args="沉默 3", at_user_id="333", text="添加状态 @未知 沉默 3"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_add_status_by_name_still_works(self, host, db_manager):
        player = await _seed(db_manager, "张三")
        replies = await _run(
            "_add_status_impl", host,
            _Event(args="张三 沉默 3", text="添加状态 张三 沉默 3"),
        )
        assert replies and "沉默" in replies[0]
        statuses = await db_manager.get_player_statuses(GROUP, player.player_id)
        assert [s["status_name"] for s in statuses] == ["沉默"]


class TestInventoryAtTarget:
    async def test_give_item_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_give_item_impl", host,
            _Event(args="铁剑 2", at_user_id=BOB_QQ, text="赐予道具 @Bob 铁剑 2"),
        )
        assert replies and "已赐予" in replies[0]
        items = await db_manager.get_player_items(GROUP, bob.player_id)
        assert items[0]["item_name"] == "铁剑" and items[0]["quantity"] == 2

    async def test_remove_item_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_item(GROUP, bob.player_id, "铁剑", 2)
        await db_manager.commit()
        replies = await _run(
            "_remove_item_impl", host,
            _Event(args="铁剑*1", at_user_id=BOB_QQ, text="收回道具 @Bob 铁剑*1"),
        )
        assert replies and "收回" in replies[0]
        items = await db_manager.get_player_items(GROUP, bob.player_id)
        assert items[0]["quantity"] == 1

    async def test_clear_inventory_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_item(GROUP, bob.player_id, "铁剑", 2)
        await db_manager.commit()
        replies = await _run(
            "_clear_inventory_impl", host,
            _Event(args="全部", at_user_id=BOB_QQ, text="清除储物空间 @Bob 全部"),
        )
        assert replies and "清空" in replies[0]
        assert await db_manager.get_player_items(GROUP, bob.player_id) == []

    async def test_inventory_at_unresolved(self, host):
        replies = await _run(
            "_give_item_impl", host,
            _Event(args="铁剑 2", at_user_id="333", text="赐予道具 @未知 铁剑 2"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_give_item_by_name_still_works(self, host, db_manager):
        player = await _seed(db_manager, "张三")
        replies = await _run(
            "_give_item_impl", host,
            _Event(args="张三 铁剑 2", text="赐予道具 张三 铁剑 2"),
        )
        assert replies and "已赐予" in replies[0]
        items = await db_manager.get_player_items(GROUP, player.player_id)
        assert items[0]["quantity"] == 2


class TestGiftAtTarget:
    async def test_gift_at(self, host, db_manager):
        await _seed(db_manager, "Alice", qq=ADMIN_QQ)
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        alice = await db_manager.get_player(GROUP, ADMIN_QQ)
        await db_manager.add_item(GROUP, alice.player_id, "铁剑", 2, grade="C")
        await db_manager.update_faith_points(GROUP, alice.player_id, 100, "seed", "seed")
        await db_manager.commit()
        host.self_player = alice

        replies = await _run(
            "_gift_item_impl", host,
            _Event(args="铁剑（C级） 1", at_user_id=BOB_QQ,
                   text="赠送道具 @Bob 铁剑（C级） 1"),
        )
        assert replies and "已扣除" in replies[0]
        gift = await db_manager.get_pending_gift(GROUP, bob.player_id)
        assert gift is not None
        assert gift["items"]["item_name"] == "铁剑"

    async def test_gift_at_unresolved(self, host, db_manager):
        alice = await _seed(db_manager, "Alice", qq=ADMIN_QQ)
        host.self_player = alice
        replies = await _run(
            "_gift_item_impl", host,
            _Event(args="铁剑（C级） 1", at_user_id="333",
                   text="赠送道具 @未知 铁剑（C级） 1"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_gift_by_name_still_works(self, host, db_manager):
        alice = await _seed(db_manager, "Alice", qq=ADMIN_QQ)
        await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_item(GROUP, alice.player_id, "铁剑", 1, grade="C")
        await db_manager.update_faith_points(GROUP, alice.player_id, 100, "seed", "seed")
        await db_manager.commit()
        host.self_player = alice

        replies = await _run(
            "_gift_item_impl", host,
            _Event(args="Bob 铁剑（C级） 1", text="赠送道具 Bob 铁剑（C级） 1"),
        )
        assert replies and "已扣除" in replies[0]


class TestQueryInventoryAtTarget:
    async def test_query_inventory_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_item(GROUP, bob.player_id, "铁剑", 2)
        await db_manager.commit()
        replies = await _run(
            "_query_inventory_impl", host,
            _Event(args="", at_user_id=BOB_QQ, text="查询储物空间 @Bob"),
        )
        assert replies and "玩家: Bob" in replies[0]

    async def test_query_inventory_at_unresolved(self, host):
        replies = await _run(
            "_query_inventory_impl", host,
            _Event(args="", at_user_id="333", text="查询储物空间 @未知"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_query_inventory_by_name_still_works(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.add_item(GROUP, bob.player_id, "铁剑", 2)
        await db_manager.commit()
        replies = await _run(
            "_query_inventory_impl", host,
            _Event(args="Bob", text="查询储物空间 Bob"),
        )
        assert replies and "玩家: Bob" in replies[0]

    async def test_query_inventory_requires_target_without_at(self, host):
        replies = await _run(
            "_query_inventory_impl", host,
            _Event(args="", text="查询储物空间"),
        )
        assert replies and "用法" in replies[0]


class TestAdminAtTarget:
    async def test_delete_at(self, host, db_manager):
        await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_admin_impl", host,
            _Event(args="删除", at_user_id=BOB_QQ, text="天梯榜管理 删除 @Bob"),
        )
        assert replies and "删除" in replies[0]
        assert await db_manager.get_player_by_name(GROUP, "Bob") is None

    async def test_reset_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ, ladder=1500, pilgrimage=200)
        replies = await _run(
            "_admin_impl", host,
            _Event(args="重置", at_user_id=BOB_QQ, text="天梯榜管理 重置 @Bob"),
        )
        assert replies and "已重置" in replies[0]
        player = await db_manager.get_player(GROUP, bob.player_id)
        assert (player.ladder_score, player.pilgrimage_score) == (1000, 100)

    async def test_clearoath_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        await db_manager.set_oathbreaker(GROUP, bob.player_id, None)
        await db_manager.commit()
        replies = await _run(
            "_admin_impl", host,
            _Event(args="清除弃誓", at_user_id=BOB_QQ, text="天梯榜管理 清除弃誓 @Bob"),
        )
        assert replies and "已清除" in replies[0]
        assert (await db_manager.get_player(GROUP, bob.player_id)).oathbreaker is False

    async def test_rename_at(self, host, db_manager):
        bob = await _seed(db_manager, "Bob", qq=BOB_QQ)
        replies = await _run(
            "_admin_impl", host,
            _Event(args="改名 鲍勃", at_user_id=BOB_QQ, text="天梯榜管理 改名 @Bob 鲍勃"),
        )
        assert replies and "鲍勃" in replies[0]
        assert (await db_manager.get_player(GROUP, bob.player_id)).player_name == "鲍勃"

    async def test_admin_at_unresolved(self, host):
        replies = await _run(
            "_admin_impl", host,
            _Event(args="重置", at_user_id="333", text="天梯榜管理 重置 @未知"),
        )
        assert replies == [AT_TARGET_UNRESOLVED]

    async def test_reset_by_name_still_works(self, host, db_manager):
        bob = await _seed(db_manager, "张三", ladder=1500)
        replies = await _run(
            "_admin_impl", host,
            _Event(args="重置 张三", text="天梯榜管理 重置 张三"),
        )
        assert replies and "已重置" in replies[0]
        assert (await db_manager.get_player(GROUP, bob.player_id)).ladder_score == 1000

    async def test_delete_by_name_still_works(self, host, db_manager):
        await _seed(db_manager, "张三")
        replies = await _run(
            "_admin_impl", host,
            _Event(args="删除 张三", text="天梯榜管理 删除 张三"),
        )
        assert replies and "删除" in replies[0]
        assert await db_manager.get_player_by_name(GROUP, "张三") is None

    async def test_rename_by_name_still_works(self, host, db_manager):
        bob = await _seed(db_manager, "张三")
        replies = await _run(
            "_admin_impl", host,
            _Event(args="改名 张三 张小三", text="天梯榜管理 改名 张三 张小三"),
        )
        assert replies and "张小三" in replies[0]
        assert (await db_manager.get_player(GROUP, bob.player_id)).player_name == "张小三"
