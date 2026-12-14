"""
储物空间容量上限（inventory_capacity）与「收回道具」编号模式的测试。

容量口径：按道具种类（player_items 的行数，同名不同等级各算一种）。
满了只拦「新增一种」，已持有的同种道具照常叠加；退回路径永远不受限。
"""

import tempfile
from pathlib import Path

import pytest

from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin
from astrbot_plugin_faith_ladder.commands.inventory import InventoryCommandsMixin
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.ladder_service import LadderService
from astrbot_plugin_faith_ladder.message_formatter import format_inventory
from astrbot_plugin_faith_ladder.plugin_config import cfg_get, schema_has
from astrbot_plugin_faith_ladder.models import Player


async def _make_service(tmpdir, capacity=None):
    db = DatabaseManager(Path(tmpdir))
    await db.initialize()
    config = {} if capacity is None else {"inventory_capacity": capacity}
    svc = LadderService(db, config_getter=lambda: dict(config))
    return db, svc


class TestCapacityConfig:
    def test_schema_has_key_with_default_50(self):
        assert schema_has("inventory_capacity") is True
        assert cfg_get({}, "inventory_capacity") == 50

    @pytest.mark.asyncio
    async def test_service_falls_back_to_50(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, svc = await _make_service(tmpdir)
            try:
                assert svc.inventory_capacity() == 50
            finally:
                await db.close()

    @pytest.mark.asyncio
    async def test_negative_config_is_clamped_to_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, svc = await _make_service(tmpdir, capacity=-5)
            try:
                assert svc.inventory_capacity() == 0
            finally:
                await db.close()


@pytest.mark.asyncio
class TestAddItemCapped:
    @pytest.fixture
    async def db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dbm = DatabaseManager(Path(tmpdir))
            await dbm.initialize()
            await dbm.upsert_player("g1", "u1", "Alice")
            yield dbm
            await dbm.close()

    async def test_new_species_rejected_when_full(self, db):
        assert await db.add_item_capped("g1", "u1", "铁剑", 1, capacity=2) is True
        assert await db.add_item_capped("g1", "u1", "生命药水", 1, capacity=2) is True
        assert await db.add_item_capped("g1", "u1", "盾牌", 1, capacity=2) is False
        items = await db.get_player_items("g1", "u1")
        assert [i["item_name"] for i in items].count("盾牌") == 0
        assert len(items) == 2

    async def test_existing_species_still_stacks_when_full(self, db):
        await db.add_item_capped("g1", "u1", "铁剑", 1, capacity=1)
        assert await db.add_item_capped("g1", "u1", "铁剑", 5, capacity=1) is True
        items = await db.get_player_items("g1", "u1")
        assert len(items) == 1
        assert items[0]["quantity"] == 6

    async def test_same_name_different_grade_counts_separately(self, db):
        await db.add_item_capped("g1", "u1", "铁剑", 1, capacity=1)
        assert await db.add_item_capped("g1", "u1", "铁剑", 1, capacity=1, grade="A") is False
        items = await db.get_player_items("g1", "u1")
        assert len(items) == 1

    async def test_capacity_zero_means_unlimited(self, db):
        for i in range(60):
            assert await db.add_item_capped("g1", "u1", f"道具{i}", 1, capacity=0) is True
        assert len(await db.get_player_items("g1", "u1")) == 60

    async def test_legacy_over_capacity_still_stacks(self, db):
        """上限被调小之前已经超限的玩家：不清退，同种仍可叠加。"""
        for i in range(5):
            await db.add_item("g1", "u1", f"道具{i}", 1)
        assert await db.add_item_capped("g1", "u1", "道具0", 3, capacity=2) is True
        assert await db.add_item_capped("g1", "u1", "新道具", 1, capacity=2) is False
        items = await db.get_player_items("g1", "u1")
        assert len(items) == 5
        assert next(i for i in items if i["item_name"] == "道具0")["quantity"] == 4

    async def test_non_positive_quantity_rejected(self, db):
        assert await db.add_item_capped("g1", "u1", "铁剑", 0, capacity=50) is False
        assert await db.get_player_items("g1", "u1") == []

    async def test_inventory_state_reports_species_and_existence(self, db):
        await db.add_item("g1", "u1", "铁剑", 2)
        species, exists = await db.inventory_state("g1", "u1", "铁剑")
        assert (species, exists) == (1, True)
        species, exists = await db.inventory_state("g1", "u1", "盾牌")
        assert (species, exists) == (1, False)
        assert await db.inventory_state("g1", "u1") == (1, False)


@pytest.mark.asyncio
class TestServiceCapping:
    @pytest.fixture
    async def service(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, svc = await _make_service(tmpdir, capacity=2)
            await db.upsert_player("g1", "u1", "Alice")
            yield svc
            await db.close()

    async def test_give_items_partial_success(self, service):
        await service.give_items("g1", "Alice", [("铁剑", 1), ("生命药水", 1)])
        ok, msg, rejected = await service.give_items(
            "g1", "Alice", [("铁剑", 2), ("盾牌", 1)]
        )
        assert ok is True
        assert rejected == ["盾牌"]
        assert "未放入" in msg
        items = await service.db.get_player_items("g1", "u1")
        assert len(items) == 2
        assert next(i for i in items if i["item_name"] == "铁剑")["quantity"] == 3

    async def test_give_items_all_rejected(self, service):
        await service.give_items("g1", "Alice", [("铁剑", 1), ("生命药水", 1)])
        ok, msg, rejected = await service.give_items("g1", "Alice", [("盾牌", 1)])
        assert ok is False
        assert rejected == ["盾牌"]
        assert "未放入" in msg

    async def test_has_room(self, service):
        await service.give_items("g1", "Alice", [("铁剑", 1), ("生命药水", 1)])
        assert await service.inventory_has_room("g1", "u1", "铁剑") is True
        assert await service.inventory_has_room("g1", "u1", "盾牌") is False

    async def test_has_room_unlimited(self, service):
        service._config_getter = lambda: {"inventory_capacity": 0}
        for i in range(10):
            await service.db.add_item("g1", "u1", f"道具{i}", 1)
        assert await service.inventory_has_room("g1", "u1", "新道具") is True

    async def test_receive_item_capped_fails_when_full(self, service):
        await service.give_items("g1", "Alice", [("铁剑", 1), ("生命药水", 1)])
        ok, msg = await service.receive_item("g1", "u1", "Alice", "盾牌", 1, capped=True)
        assert ok is False
        assert "已满" in msg
        assert len(await service.db.get_player_items("g1", "u1")) == 2

    async def test_receive_item_uncapped_is_refund_path(self, service):
        """退回路径（默认 capped=False）永远能写入，否则道具会凭空消失。"""
        await service.give_items("g1", "Alice", [("铁剑", 1), ("生命药水", 1)])
        ok, _ = await service.receive_item("g1", "u1", "Alice", "盾牌", 1)
        assert ok is True
        assert len(await service.db.get_player_items("g1", "u1")) == 3

    async def test_inventory_text_shows_capacity(self, service):
        await service.give_items("g1", "Alice", [("铁剑", 2)])
        text = await service.get_inventory_text("g1", "Alice")
        assert "容量: 1/2" in text


@pytest.mark.asyncio
class TestBatchEntryCapping:
    @pytest.fixture
    async def service(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db, svc = await _make_service(tmpdir, capacity=1)
            await db.upsert_player("g1", "u1", "Alice")
            await svc.db.add_item("g1", "u1", "铁剑", 1)
            yield svc
            await db.close()

    async def test_rejected_item_does_not_block_scores(self, service):
        parsed = [{
            "name": "Alice",
            "ladder_delta": 16,
            "pilgrimage_delta": 2,
            "items": ["盾牌"],
        }]
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 1
        assert skipped == []
        assert any("未放入" in d and "盾牌" in d for d in details)
        player = await service.db.get_player_by_name("g1", "Alice")
        assert player.ladder_score == 1016
        items = await service.db.get_player_items("g1", "u1")
        assert [i["item_name"] for i in items] == ["铁剑"]


class TestFormatInventoryCapacity:
    ITEMS = [
        {"item_name": "铁剑", "grade": None, "quantity": 2},
        {"item_name": "生命药水", "grade": None, "quantity": 5},
    ]

    def test_capacity_line_present(self):
        result = format_inventory("Alice", self.ITEMS, capacity=50)
        assert "容量: 2/50" in result

    def test_over_capacity_is_flagged(self):
        result = format_inventory("Alice", self.ITEMS, capacity=1)
        assert "容量: 2/1（已超出）" in result

    def test_no_capacity_line_without_capacity(self):
        result = format_inventory("Alice", self.ITEMS)
        assert "容量" not in result
        assert result == (
            "═══ 储物空间 ═══\n玩家: Alice\n\n1. 铁剑×2\n2. 生命药水×5"
        )

    def test_zero_capacity_means_no_line(self):
        assert "容量" not in format_inventory("Alice", self.ITEMS, capacity=0)

    def test_empty_inventory_with_capacity(self):
        result = format_inventory("Alice", [], capacity=50)
        assert "容量: 0/50" in result
        assert "储物空间满满当当" in result


# ── 赠送链路的容量检查 ──


class _GiftHost(ConfigMixin, GateMixin, GiftCommandsMixin):
    """接受道具的最小宿主：走真实的 db + ladder_service。"""

    def __init__(self, db, config):
        self.config = config
        self.db_manager = db
        self.ladder_service = LadderService(db, config_getter=lambda: dict(config))
        self._is_god = False
        self._receiver = None
        self.cooldown_manager = CooldownManager()

    async def _check_perm(self, event):
        return self._is_god

    def _get_group_id(self, event):
        return "g1"

    def _get_args(self, event, name):
        return ""

    async def _resolve_self_player(self, event):
        return self._receiver

    async def _resolve_player_name(self, event):
        return self._receiver.player_name if self._receiver else None


@pytest.mark.asyncio
class TestGiftCapacity:
    @pytest.fixture
    async def env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(Path(tmpdir))
            await db.initialize()
            await db.upsert_player("g1", "u1", "Alice")
            await db.upsert_player("g1", "u2", "Bob")
            yield db
            await db.close()

    async def test_accept_failure_refunds_sender(self, env):
        """接收方满了：道具必须退回发送方，不能凭空消失（pending 已被认领删除）。"""
        import json
        await env.add_item("g1", "u2", "铁剑", 1)  # 接收方已有 1 种，容量设为 1
        host = _GiftHost(env, {"inventory_capacity": 1, "feature_gift_enabled": True})
        host._receiver = Player(player_id="u2", group_id="g1", player_name="Bob")
        # 发送方 Alice 的道具已在赠送发起时扣掉，只留 pending 记录
        await env.save_pending_gift(
            "g1", "u2", "u1", "Alice", "Bob",
            json.dumps({"item_name": "盾牌", "grade": None, "quantity": 1}),
        )

        from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin as M
        results = [r async for r in M._accept_gift_impl(host, _Event())]

        assert await env.get_pending_gift("g1", "u2") is None
        bob_items = await env.get_player_items("g1", "u2")
        assert [i["item_name"] for i in bob_items] == ["铁剑"], "满了不该放进去"
        alice_items = await env.get_player_items("g1", "u1")
        assert [i["item_name"] for i in alice_items] == ["盾牌"], "必须退回发送方"
        assert "已退回" in results[0]

    async def test_accept_failure_does_not_consume_daily_quota(self, env):
        import json
        await env.add_item("g1", "u2", "铁剑", 1)
        host = _GiftHost(env, {"inventory_capacity": 1, "feature_gift_enabled": True})
        host._receiver = Player(player_id="u2", group_id="g1", player_name="Bob")
        await env.save_pending_gift(
            "g1", "u2", "u1", "Alice", "Bob",
            json.dumps({"item_name": "盾牌", "grade": None, "quantity": 1}),
        )
        from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin as M
        [r async for r in M._accept_gift_impl(host, _Event())]
        assert await env.count_gift_accepts_today("g1", "u2") == 0

    async def test_accept_success_when_room(self, env):
        import json
        host = _GiftHost(env, {"inventory_capacity": 5, "feature_gift_enabled": True})
        host._receiver = Player(player_id="u2", group_id="g1", player_name="Bob")
        await env.save_pending_gift(
            "g1", "u2", "u1", "Alice", "Bob",
            json.dumps({"item_name": "盾牌", "grade": None, "quantity": 2}),
        )
        from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin as M
        results = [r async for r in M._accept_gift_impl(host, _Event())]
        assert "已接受" in results[0]
        assert await env.count_gift_accepts_today("g1", "u2") == 1

    async def test_has_room_allows_existing_species(self, env):
        await env.add_item("g1", "u2", "铁剑", 1)
        svc = LadderService(env, config_getter=lambda: {"inventory_capacity": 1})
        assert await svc.inventory_has_room("g1", "u2", "铁剑") is True
        assert await svc.inventory_has_room("g1", "u2", "盾牌") is False

    async def test_send_precheck_refunds_immediately_and_skips_pending(self, env):
        """接收方放不下：当场退回发送方，不写 pending（不用等到超时）。"""
        from astrbot_plugin_faith_ladder.item_utils import parse_item_args
        await env.add_item("g1", "u1", "盾牌", 1)          # 发送方持有
        await env.add_item("g1", "u2", "铁剑", 1)          # 接收方已满（容量 1）
        host = _GiftHost(env, {"inventory_capacity": 1, "feature_gift_enabled": True})
        host._receiver = Player(player_id="u1", group_id="g1", player_name="Alice")
        host._parse_item_args = parse_item_args
        host._get_args = lambda event, name: "Bob 盾牌 1"

        from astrbot_plugin_faith_ladder.commands.gift import GiftCommandsMixin as M
        results = [r async for r in M._gift_item_impl(host, _Event())]

        assert "已满" in results[0] and "已退回" in results[0]
        assert await env.get_pending_gift("g1", "u2") is None
        assert (await env.get_player_items("g1", "u1"))[0]["quantity"] == 1, "道具必须退回发送方"


# ── 「收回道具」编号模式 ──


class _Event:
    def __init__(self, sender_id="999"):
        self._sender_id = sender_id

    def get_sender_id(self):
        return self._sender_id

    def plain_result(self, text):
        return text


class _ServiceStub:
    """记录 take_items 的入参，不碰数据库。"""

    def __init__(self):
        self.calls = []

    async def take_items(self, group_id, player_name, items):
        self.calls.append((group_id, player_name, items))
        return True, "ok"


class _Host(ConfigMixin, GateMixin, InventoryCommandsMixin):
    def __init__(self, db_manager, config, args, inventory):
        self.config = config
        self.db_manager = db_manager
        self.ladder_service = _ServiceStub()
        self._args = args
        self._inventory = inventory

    async def _check_perm(self, event):
        return True

    def _get_group_id(self, event):
        return "100"

    def _get_args(self, event, name):
        return self._args

    async def _get_god_faith(self, user_id):
        return None

    def _get_faith_message(self, faith, key, **kwargs):
        return None


class _DbStub:
    def __init__(self, inventory):
        self._inventory = inventory

    async def get_player_by_name(self, group_id, name):
        return Player(player_id="u1", group_id="100", player_name=name)

    async def get_player_items(self, group_id, player_id):
        return list(self._inventory)


def _make_inventory(n):
    # 编号按 get_player_items 的返回顺序（等级降序），这里造 12 件无等级道具
    return [
        {"item_name": f"道具{i}", "grade": None, "quantity": i + 1}
        for i in range(n)
    ]


async def _run_remove(inventory, args):
    host = _Host(_DbStub(inventory), {}, args, inventory)
    results = [r async for r in InventoryCommandsMixin._remove_item_impl(host, _Event())]
    return results, host.ladder_service.calls


@pytest.mark.asyncio
class TestRemoveByIndex:
    async def test_multiple_indices_map_to_those_rows(self):
        """`收回道具 name 11 13` 收的是第 11、13 项，各自全部数量。"""
        inventory = _make_inventory(13)
        results, calls = await _run_remove(inventory, "name 11 13")
        assert len(calls) == 1
        _, player_name, items = calls[0]
        assert player_name == "name"
        # 第 11 项 = inventory[10]，第 13 项 = inventory[12]；数量 None = 全部收回
        assert items == [("道具10", None), ("道具12", None)]
        assert results == ["ok"]

    async def test_one_bad_index_aborts_everything(self):
        """一处越界就整条不执行（既有行为，这里钉住）。"""
        inventory = _make_inventory(12)
        results, calls = await _run_remove(inventory, "name 11 13")
        assert calls == [], "越界时不该调用 take_items"
        assert "13" in results[0]
        assert "1-12" in results[0]

    async def test_fullwidth_digits_are_recognized(self):
        inventory = _make_inventory(3)
        _, calls = await _run_remove(inventory, "name １１ ２")
        # 全角 11 越界 => 整体不执行
        assert calls == []

    async def test_item_name_mode_when_not_all_digits(self):
        inventory = _make_inventory(3)
        _, calls = await _run_remove(inventory, "name 道具1")
        assert calls[0][2] == [("道具1", None)]
