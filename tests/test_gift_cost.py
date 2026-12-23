"""赠送道具手续费（信仰点）与原子回滚测试。"""

import json

import pytest

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.item_utils import parse_item_args
from astrbot_plugin_faith_ladder.ladder_service import LadderService
from astrbot_plugin_faith_ladder.models import Player


async def _seed(db, points=100, item=("铁剑", 1, "C")):
    await db.upsert_player("g1", "u1", "Alice")
    await db.upsert_player("g1", "u2", "Bob")
    await db.update_faith_points("g1", "u1", points, "test", "seed")
    if item:
        await db.add_item("g1", "u1", item[0], item[1], grade=item[2])


async def _send(svc, raw="铁剑（C级）", quantity=1):
    return await svc.send_gift(
        "g1", "u1", "Alice", "u2", "Bob", raw, quantity
    )


@pytest.mark.asyncio
class TestGiftPointCost:
    @pytest.mark.parametrize(
        "grade,cost",
        [
            ("C", 10), ("B", 20), ("A", 30),
            ("S", 40), ("SS", 50), ("SSS", 60),
        ],
    )
    async def test_grade_unit_cost(self, db_manager, grade, cost):
        await _seed(db_manager, item=("测试道具", 1, grade))
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, f"测试道具（{grade}级）", 1)
        assert out.ok is True and out.code == "ok"
        assert out.grade == grade and out.cost == cost
        assert out.balance == 100 - cost
        assert (await db_manager.get_player("g1", "u1")).faith_points == 100 - cost
        gift = await db_manager.get_pending_gift("g1", "u2")
        assert gift["items"]["point_cost"] == cost

    async def test_cost_multiplies_quantity(self, db_manager):
        await _seed(db_manager, item=("铁剑", 3, "C"))
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑（C级）", 3)
        assert out.ok is True
        assert out.cost == 30 and out.balance == 70
        assert await db_manager.get_player_items("g1", "u1") == []
        gift = await db_manager.get_pending_gift("g1", "u2")
        assert gift["items"]["quantity"] == 3

    async def test_ungraded_rejected_zero_write(self, db_manager):
        await _seed(db_manager, item=("铁剑", 1, None))
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑", 1)
        assert out.ok is False and out.code == "ungraded"
        assert "等级" in out.message
        assert (await db_manager.get_player("g1", "u1")).faith_points == 100
        assert len(await db_manager.get_player_items("g1", "u1")) == 1
        assert await db_manager.get_pending_gift("g1", "u2") is None

    async def test_insufficient_points_rolls_back_item(self, db_manager):
        await _seed(db_manager, points=5, item=("铁剑", 1, "C"))
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑（C级）", 1)
        assert out.ok is False and out.code == "insufficient_points"
        assert "不足" in out.message and "10" in out.message
        assert "需 10，当前 5" in out.message, "提示要写清所需与余额"
        assert (await db_manager.get_player("g1", "u1")).faith_points == 5
        items = await db_manager.get_player_items("g1", "u1")
        assert len(items) == 1 and items[0]["quantity"] == 1
        assert await db_manager.get_pending_gift("g1", "u2") is None

    async def test_receiver_full_rolls_back_item_and_points(self, db_manager):
        await _seed(db_manager, item=("铁剑", 1, "C"))
        await db_manager.add_item("g1", "u2", "盾牌", 1, grade="C")
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 1})
        out = await _send(svc, "铁剑（C级）", 1)
        assert out.ok is False and out.code == "receiver_full"
        assert "已满" in out.message and "已退回" in out.message
        assert (await db_manager.get_player("g1", "u1")).faith_points == 100
        assert (await db_manager.get_player_items("g1", "u1"))[0]["quantity"] == 1
        assert await db_manager.get_pending_gift("g1", "u2") is None

    async def test_pending_exists_zero_write(self, db_manager):
        await _seed(db_manager, item=("铁剑", 1, "C"))
        await db_manager.save_pending_gift(
            "g1", "u2", "u3", "Carol", "Bob",
            json.dumps({"item_name": "药水", "grade": "C", "quantity": 1}),
        )
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑（C级）", 1)
        assert out.ok is False and out.code == "pending_exists"
        assert "有待处理赠送" in out.message, "简略文案仍要说明原因"
        assert (await db_manager.get_player("g1", "u1")).faith_points == 100
        assert (await db_manager.get_player_items("g1", "u1"))[0]["quantity"] == 1

    async def test_ambiguous_same_name_requires_grade(self, db_manager):
        await _seed(db_manager)
        await db_manager.add_item("g1", "u1", "铁剑", 2, grade="A")
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑", 1)
        assert out.ok is False and out.code == "ambiguous"
        assert (await db_manager.get_player("g1", "u1")).faith_points == 100
        items = {i["grade"]: i["quantity"] for i in await db_manager.get_player_items("g1", "u1")}
        assert items == {"A": 2, "C": 1}

    async def test_explicit_grade_costs_that_grade(self, db_manager):
        await _seed(db_manager)
        await db_manager.add_item("g1", "u1", "铁剑", 2, grade="A")
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑（C级）", 1)
        assert out.ok is True and out.grade == "C" and out.cost == 10
        items = {i["grade"]: i["quantity"] for i in await db_manager.get_player_items("g1", "u1")}
        assert items == {"A": 2}

    async def test_timeout_refunds_item_but_not_points(self, db_manager):
        await _seed(db_manager, item=("铁剑", 1, "C"))
        svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 50})
        out = await _send(svc, "铁剑（C级）", 1)
        assert out.ok is True
        assert (await db_manager.get_player("g1", "u1")).faith_points == 90
        assert await svc.cleanup_expired_gifts(max_age_seconds=-1) == 1
        assert (await db_manager.get_player_items("g1", "u1"))[0]["quantity"] == 1
        assert (await db_manager.get_player("g1", "u1")).faith_points == 90


@pytest.mark.asyncio
class TestSavePendingConflict:
    async def test_conflict_returns_false_and_outer_savepoint_rolls_back(
        self, db_manager
    ):
        await _seed(db_manager)
        await db_manager.save_pending_gift(
            "g1", "u2", "u1", "Alice", "Bob",
            json.dumps({"item_name": "铁剑", "grade": "C", "quantity": 1}),
        )
        await db_manager.add_item("g1", "u1", "未提交标记", 1, grade="C")

        with pytest.raises(RuntimeError):
            async with db_manager.transaction_savepoint():
                saved = await db_manager.save_pending_gift(
                    "g1", "u2", "u1", "Alice", "Bob",
                    json.dumps({"item_name": "盾牌", "grade": "C", "quantity": 1}),
                    commit=False,
                )
                assert saved is False
                raise RuntimeError("abort")

        kept = await db_manager.get_pending_gift("g1", "u2")
        assert kept["items"]["item_name"] == "铁剑"
        names = [i["item_name"] for i in await db_manager.get_player_items("g1", "u1")]
        assert "未提交标记" in names, "回滚只应撤销 savepoint 内的写入"


class _GiftCommandHost(ConfigMixin, GateMixin, GiftCommandsMixin):
    def __init__(self, db, config):
        self.config = config
        self.db_manager = db
        self.ladder_service = LadderService(db, config_getter=lambda: dict(config))
        self._is_god = False
        self._receiver = None
        self._args = ""
        self.cooldown_manager = CooldownManager()

    async def _check_perm(self, event):
        return self._is_god

    def _get_group_id(self, event):
        return "g1"

    def _get_args(self, event, name):
        return self._args

    async def _resolve_self_player(self, event):
        return self._receiver

    async def _resolve_player_name(self, event):
        return self._receiver.player_name if self._receiver else None


class _Event:
    def get_sender_id(self):
        return "999"

    def plain_result(self, text):
        return text


@pytest.mark.asyncio
async def test_gift_command_success_shows_fee(db_manager):
    await _seed(db_manager, item=("铁剑", 2, "C"))
    host = _GiftCommandHost(
        db_manager, {"inventory_capacity": 50, "feature_gift_enabled": True}
    )
    host._receiver = Player(player_id="u1", group_id="g1", player_name="Alice")
    host._parse_item_args = parse_item_args
    host._args = "Bob 铁剑（C级） 2"

    results = [r async for r in host._gift_item_impl(_Event())]
    assert len(results) == 1
    assert "已扣除 Alice 信仰点 20（余额 80）" in results[0]
    assert "手续费：20 信仰点" in results[0]
    assert "等待 Bob 接受" in results[0]
    assert (await db_manager.get_player("g1", "u1")).faith_points == 80


@pytest.mark.asyncio
async def test_gift_send_cooldown_blocks(db_manager):
    """赠送 120s 冷却：参数与 pending 都合法，但窗口内直接拦。"""
    await _seed(db_manager, item=("铁剑", 2, "C"))
    host = _GiftCommandHost(
        db_manager, {"inventory_capacity": 50, "feature_gift_enabled": True}
    )
    host._receiver = Player(player_id="u1", group_id="g1", player_name="Alice")
    host._parse_item_args = parse_item_args
    host._args = "Bob 铁剑（C级） 2"
    host.cooldown_manager.set_cooldown("999:gift_send")

    results = [r async for r in host._gift_item_impl(_Event())]
    assert results and "赠送冷却中" in results[0]
    # 冷却拦截不应扣道具/扣点
    assert (await db_manager.get_player("g1", "u1")).faith_points == 100
    assert (await db_manager.get_player_items("g1", "u1"))[0]["quantity"] == 2


@pytest.mark.asyncio
async def test_accept_capacity_full_refunds_item_but_not_fee(db_manager):
    """发起成功后接收方才满：道具退回发送方，已扣手续费不退。"""
    await _seed(db_manager, item=("铁剑", 1, "C"))
    svc = LadderService(db_manager, config_getter=lambda: {"inventory_capacity": 1})
    out = await _send(svc, "铁剑（C级）", 1)
    assert out.ok is True
    assert (await db_manager.get_player("g1", "u1")).faith_points == 90

    # 发起时 Bob 还有空位；发起后 Bob 放入了另一种道具，容量变满。
    await db_manager.add_item("g1", "u2", "盾牌", 1, grade="C")
    host = _GiftCommandHost(
        db_manager, {"inventory_capacity": 1, "feature_gift_enabled": True}
    )
    host._receiver = Player(player_id="u2", group_id="g1", player_name="Bob")

    results = [r async for r in host._accept_gift_impl(_Event())]
    assert "已退回" in results[0]
    assert (await db_manager.get_player("g1", "u1")).faith_points == 90
    assert (await db_manager.get_player_items("g1", "u1"))[0]["quantity"] == 1
    assert await db_manager.get_pending_gift("g1", "u2") is None
