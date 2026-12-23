"""道具抽奖/列表/分解/发扣点指令层测试。"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder import lottery_messages as lottery_messages_module
from astrbot_plugin_faith_ladder import lottery_service as lottery_service_module
from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.lottery import LotteryCommandsMixin
from astrbot_plugin_faith_ladder.cooldown import CooldownManager
from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.lottery_service import LotteryService
from astrbot_plugin_faith_ladder.models import VALID_FAITHS
from astrbot_plugin_faith_ladder.text_utils import extract_args


def _pool_dict(complete=True):
    data = {}
    n = 0
    for index, faith in enumerate(VALID_FAITHS):
        if not complete and index == 0:
            data[faith] = {"C": [], "B": [], "A": []}
            continue
        groups = {}
        for grade, count in (("C", 2), ("B", 2), ("A", 1)):
            names = []
            for _ in range(count):
                n += 1
                names.append(f"{faith}{grade}{n}")
            groups[grade] = names
        data[faith] = groups
    return data


class _FakeRandom:
    def __init__(self, roll=0.5):
        self.roll = roll

    def random(self):
        return self.roll

    def choice(self, seq):
        return seq[0]


class _Event:
    def __init__(self, text, group="g1", sender="100", message_id="m1"):
        self.message_str = text
        self._sender = sender
        self.message_obj = SimpleNamespace(group_id=group, message_id=message_id)
        self.results = []
        self.stopped = False
        self.at_user_id = None

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return "bot"

    def plain_result(self, text):
        self.results.append(text)
        return text

    def stop_event(self):
        self.stopped = True


class _Host(ConfigMixin, GateMixin, LotteryCommandsMixin):
    def __init__(self, db, service, player=None, config=None):
        self.db_manager = db
        self.lottery_service = service
        self.player = player
        self.config = config or {}
        self.cooldown_manager = CooldownManager()
        self.forward_ok = True
        self.forwarded = []
        self.is_god = True

    def _get_group_id(self, event):
        return event.message_obj.group_id

    def _get_args(self, event, cmd_name):
        return extract_args(event.message_str, cmd_name)

    async def _resolve_self_player(self, event):
        return self.player

    async def _resolve_self_player_lenient(self, event):
        return self.player

    async def _check_perm(self, event):
        return self.is_god

    async def _get_at_user_id(self, event):
        return event.at_user_id

    async def _resolve_player_by_at(self, group_id, at_id, event):
        return await self.db_manager.get_player_by_qq(group_id, at_id), None

    async def _send_forward_text(self, event, group_id, nickname, text):
        self.forwarded.append((str(group_id), nickname, text))
        if not self.forward_ok:
            return False
        event.stop_event()
        return True


async def _collect(agen):
    return [item async for item in agen]


@pytest_asyncio.fixture
async def ctx(db_manager, tmp_path, monkeypatch):
    path = tmp_path / "lottery_pool.json"
    path.write_text(json.dumps(_pool_dict(), ensure_ascii=False), encoding="utf-8")
    svc = LotteryService(db_manager, capacity_getter=lambda: 50, pool_path=path)
    await db_manager.upsert_player("g1", "u1", "Alice")
    await db_manager.upsert_player("g1", "u2", "Bob")
    await db_manager.set_player_qq("g1", "u2", "222")
    await db_manager.update_faith_points("g1", "u1", 10000, "test", "seed")
    player = await db_manager.get_player("g1", "u1")
    host = _Host(db_manager, svc, player)
    monkeypatch.setattr(lottery_service_module, "random", _FakeRandom(0.5))
    return db_manager, svc, host, player, path


@pytest.mark.asyncio
class TestDrawCommands:
    async def test_single_and_ten(self, ctx):
        db, svc, host, player, _ = ctx
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖")))
        assert replies and "单抽" in replies[0]
        assert (await db.get_player("g1", "u1")).faith_points == 10000 - constants.LOTTERY_SINGLE_COST

        host.cooldown_manager.clear_all()
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖 十连", message_id="m2")))
        assert replies and "十连" in replies[0]

    async def test_unbound(self, ctx):
        db, svc, host, player, _ = ctx
        host.player = None
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖")))
        assert replies and "绑定 QQ" in replies[0]

    async def test_feature_off_silent(self, ctx):
        db, svc, host, player, _ = ctx
        host.config = {"feature_lottery_enabled": False}
        event = _Event("道具抽奖")
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies == []
        assert event.stopped is True

    async def test_cooldown_claim_blocks_second(self, ctx):
        db, svc, host, player, _ = ctx
        first = await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        assert first
        second_event = _Event("道具抽奖", message_id="m2")
        second = await _collect(host._lottery_draw_impl(second_event))
        assert second and "冷却中" in second[0]
        assert second_event.stopped is True
        third_event = _Event("道具抽奖", message_id="m3")
        assert await _collect(host._lottery_draw_impl(third_event)) == []
        assert third_event.stopped is True
        balance = (await db.get_player("g1", "u1")).faith_points
        assert balance == 10000 - constants.LOTTERY_SINGLE_COST

    async def test_failed_draw_clears_cooldown(self, ctx):
        db, svc, host, player, _ = ctx
        await db.update_faith_points("g1", "u1", -9900, "test", "drain")
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        assert replies and "不足" in replies[0]
        assert host.cooldown_manager.check_cooldown("100:lottery_draw", 60) is True

    async def test_replay_same_message(self, ctx):
        db, svc, host, player, _ = ctx
        first = await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        assert first
        second = await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        assert second and "未重复扣点" in second[0]
        assert (await db.get_player("g1", "u1")).faith_points == 10000 - constants.LOTTERY_SINGLE_COST

    async def test_record(self, ctx):
        db, svc, host, player, _ = ctx
        await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice", message_id="m2"))
        )
        assert replies and replies[0].startswith("【最近一次抽奖】Alice ")

    async def test_record_has_independent_600s_cooldown(self, ctx):
        """记录独立 600s：不拦抽奖，抽奖也不解记录窗口。"""
        db, svc, host, player, _ = ctx
        first = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice", message_id="r1"))
        )
        assert first == ["Alice 暂无抽奖记录。"]

        second_event = _Event("道具抽奖 记录 Alice", message_id="r2")
        second = await _collect(host._lottery_draw_impl(second_event))
        assert second and "抽奖记录冷却中" in second[0]
        assert second_event.stopped is True

        # 记录窗口不挡抽奖
        draw = await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        assert draw and "单抽" in draw[0]

    async def test_record_requires_target_without_consuming_cooldown(self, ctx):
        """诸神不带目标只回用法，不占 600s 窗口。"""
        db, svc, host, player, _ = ctx
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖 记录")))
        assert replies == [lottery_messages_module.LOTTERY_RECORD_USAGE]
        assert host.cooldown_manager.check_cooldown("100:lottery_record", 60) is True

    async def test_record_non_god_denied_without_consuming_cooldown(self, ctx):
        db, svc, host, player, _ = ctx
        host.is_god = False
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice"))
        )
        assert replies and "唯诸神" in replies[0]
        assert host.cooldown_manager.check_cooldown("100:lottery_record", 60) is True

    async def test_record_feature_off_non_god_silent(self, ctx):
        db, svc, host, player, _ = ctx
        host.is_god = False
        host.config = {"feature_lottery_enabled": False}
        event = _Event("道具抽奖 记录 Alice")
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies == []
        assert event.stopped is True
        assert host.cooldown_manager.check_cooldown("100:lottery_record", 60) is True

    async def test_record_feature_off_god_still_works(self, ctx):
        """功能关闭时诸神记录仍可用（与抽奖列表/重置概率同口径）。"""
        db, svc, host, player, _ = ctx
        host.config = {"feature_lottery_enabled": False}
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice"))
        )
        assert replies == ["Alice 暂无抽奖记录。"]

    async def test_record_god_needs_no_player_record_or_binding(self, ctx):
        """诸神本人没有玩家记录/未绑定 QQ 也能查别人。"""
        db, svc, host, player, _ = ctx
        host.player = None
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice"))
        )
        assert replies == ["Alice 暂无抽奖记录。"]
        assert all("绑定 QQ" not in r for r in replies)

    async def test_record_target_without_draws_is_empty(self, ctx):
        db, svc, host, player, _ = ctx
        await _collect(host._lottery_draw_impl(_Event("道具抽奖", message_id="m1")))
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Bob", message_id="m2"))
        )
        assert replies == ["Bob 暂无抽奖记录。"]

    async def test_status_block_stops_draw_without_charge_or_write(self, ctx):
        """状态阻断「抽奖」：拦下抽奖，不扣信仰点、不写记录、不占冷却。"""
        db, svc, host, player, _ = ctx
        await db.add_status("g1", "u1", "沉默", 2, "lottery_draw")
        await db.commit()
        event = _Event("道具抽奖", message_id="m1")
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies and "无法抽奖" in replies[0]
        assert (await db.get_player("g1", "u1")).faith_points == 10000
        assert await db.get_recent_draws("g1", "u1") == []
        assert host.cooldown_manager.check_cooldown("100:lottery_draw", 60) is True

    async def test_status_block_does_not_block_record(self, ctx):
        """阻断「抽奖」不影响诸神查看记录（记录走 _gate(event, None)）。"""
        db, svc, host, player, _ = ctx
        await db.add_status("g1", "u1", "沉默", 2, "lottery_draw")
        await db.commit()
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice", message_id="m1"))
        )
        assert replies == ["Alice 暂无抽奖记录。"]

    async def test_record_unknown_target_without_consuming_cooldown(self, ctx):
        db, svc, host, player, _ = ctx
        replies = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 不存在"))
        )
        assert replies and "未寻找到" in replies[0]
        assert host.cooldown_manager.check_cooldown("100:lottery_record", 60) is True

    async def test_record_by_at(self, ctx):
        """@ 目标先认 QQ 绑定：@222（Bob）查到 Bob 自己的记录。"""
        db, svc, host, player, _ = ctx
        await db.update_faith_points("g1", "222", 10000, "test", "seed")
        host.player = await db.get_player("g1", "222")
        draw = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="m1"))
        )
        assert draw

        event = _Event("道具抽奖 记录", message_id="m2")
        event.at_user_id = "222"
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies and "最近一次抽奖" in replies[0]

    async def test_record_by_unknown_at_is_not_found(self, ctx):
        db, svc, host, player, _ = ctx
        event = _Event("道具抽奖 记录", message_id="m1")
        event.at_user_id = "999"
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies and "未寻找到" in replies[0]
        assert "@999" in replies[0]

    async def test_record_cooldown_is_per_sender_not_target(self, ctx):
        """冷却按发送者：101 的记录查询不受 100 刚查过的影响。"""
        db, svc, host, player, _ = ctx
        await _collect(
            host._lottery_draw_impl(_Event("道具抽奖 记录 Alice", message_id="r1"))
        )
        other = _Event("道具抽奖 记录 Alice", message_id="r2", sender="101")
        replies = await _collect(host._lottery_draw_impl(other))
        assert replies == ["Alice 暂无抽奖记录。"]

    async def test_missing_message_id_still_draws(self, ctx):
        db, svc, host, player, _ = ctx
        event = _Event("道具抽奖")
        event.message_obj = SimpleNamespace(group_id="g1")
        replies = await _collect(host._lottery_draw_impl(event))
        assert replies and "单抽" in replies[0]

    async def test_exception_generic_and_clears(self, ctx, monkeypatch):
        db, svc, host, player, _ = ctx

        async def boom(*args, **kwargs):
            raise RuntimeError("db")

        monkeypatch.setattr(svc, "draw", boom)
        replies = await _collect(host._lottery_draw_impl(_Event("道具抽奖")))
        assert replies and "已回滚" in replies[0]
        assert host.cooldown_manager.check_cooldown("100:lottery_draw", 60) is True

    async def test_crossing_broadcasts_and_next_draw_uses_new_rate(
        self, ctx, monkeypatch
    ):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 9_900)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom(0.015))

        first = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="m1"))
        )
        assert len(first) == 2, "个人回执 + 群播报"
        assert "全群累计投入达到 10000 点" in first[0]
        assert first[1].startswith("【全群抽奖概率提升】")
        assert await db.get_lottery_group_invested("g1") == 10_060

        # 本次 0.015 在旧档是 B；清冷却后下一抽在新档是 A。
        host.cooldown_manager.clear_all()
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom(0.015))
        second = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="m2"))
        )
        assert len(second) == 1, "未跨档不再播报"
        assert "诞育A" in second[0] or "（A级）" in second[0]
        assert await db.get_lottery_group_invested("g1") == 10_220
        assert "全群累计投入达到 20000 点" not in second[0]

    async def test_crossing_at_cap_broadcasts_once(self, ctx, monkeypatch):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 39_900)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom(0.045))

        first = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="m1"))
        )
        assert len(first) == 2
        assert "达到 40000 点" in first[0]
        assert "已封顶" in first[0]
        assert "A 级基础概率提升至 5%" in first[0]
        assert "C 级降至 66%" in first[0]
        assert await db.get_lottery_group_invested("g1") == 40_060

    async def test_crossing_replay_does_not_rebroadcast(self, ctx, monkeypatch):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 9_900)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom(0.015))

        first = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="same"))
        )
        assert len(first) == 2
        host.cooldown_manager.clear_all()
        replay = await _collect(
            host._lottery_draw_impl(_Event("道具抽奖", message_id="same"))
        )
        assert len(replay) == 1
        assert "未重复扣点" in replay[0]
        assert await db.get_lottery_group_invested("g1") == 10_060


@pytest.mark.asyncio
class TestListCommands:
    async def test_complete_list_forward_and_group_cooldown(self, ctx):
        db, svc, host, player, _ = ctx
        event = _Event("抽奖列表", group="g1")
        replies = await _collect(host._lottery_list_impl(event))
        assert replies == []
        assert event.stopped is True
        assert host.forwarded and "A级" in host.forwarded[0][2]

        second = _Event("抽奖列表", group="g1", sender="101")
        replies2 = await _collect(host._lottery_list_impl(second))
        assert replies2 and "冷却中" in replies2[0]
        assert second.stopped is True
        third = _Event("抽奖列表", group="g1", sender="102")
        assert await _collect(host._lottery_list_impl(third)) == []
        assert third.stopped is True
        assert len(host.forwarded) == 1

        other = _Event("抽奖列表", group="g2")
        await _collect(host._lottery_list_impl(other))
        assert len(host.forwarded) == 2

    async def test_incomplete_does_not_consume_hour(self, ctx, tmp_path):
        db, svc, host, player, _ = ctx
        path = tmp_path / "incomplete.json"
        path.write_text(json.dumps(_pool_dict(complete=False), ensure_ascii=False), encoding="utf-8")
        host.lottery_service = LotteryService(db, capacity_getter=lambda: 50, pool_path=path)
        first = _Event("抽奖列表", group="g1")
        await _collect(host._lottery_list_impl(first))
        assert host.forwarded
        second = _Event("抽奖列表", group="g1", sender="101")
        await _collect(host._lottery_list_impl(second))
        assert len(host.forwarded) == 2, "未完成不应占用 1 小时冷却"

    async def test_forward_fallback_chunks(self, ctx):
        db, svc, host, player, _ = ctx
        host.forward_ok = False
        replies = await _collect(host._lottery_list_impl(_Event("抽奖列表")))
        assert replies
        assert any("A级" in r for r in replies)

    async def test_feature_off_keeps_admin_list(self, ctx):
        """关闭抽奖隐藏玩家指令，但诸神列表仍可用。"""
        db, svc, host, player, _ = ctx
        host.config = {"feature_lottery_enabled": False}
        event = _Event("抽奖列表")
        replies = await _collect(host._lottery_list_impl(event))
        assert replies == []
        assert event.stopped is True
        assert host.forwarded

    async def test_feature_off_non_god_silent(self, ctx):
        db, svc, host, player, _ = ctx
        host.is_god = False
        host.config = {"feature_lottery_enabled": False}
        event = _Event("抽奖列表")
        replies = await _collect(host._lottery_list_impl(event))
        assert replies == []
        assert event.stopped is True
        assert host.forwarded == []

    async def test_non_god_denied_without_consuming_cooldown(self, ctx):
        db, svc, host, player, _ = ctx
        host.is_god = False
        event = _Event("抽奖列表")
        replies = await _collect(host._lottery_list_impl(event))
        assert replies and "唯诸神" in replies[0]
        assert host.forwarded == []
        assert host.cooldown_manager.check_cooldown("g1:lottery_list", 3600) is True

    async def test_list_shows_current_rates(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 12_500)
        await _collect(host._lottery_list_impl(_Event("抽奖列表")))
        text = host.forwarded[0][2]
        assert "全群累计投入：12500 点（下一档 20000）" in text
        assert "当前基础概率：A 2% · B 25% · C 69% · 空 4%" in text

    async def test_list_shows_capped_rates(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 40_000)
        await _collect(host._lottery_list_impl(_Event("抽奖列表")))
        text = host.forwarded[0][2]
        assert "全群累计投入：40000 点（已封顶）" in text
        assert "当前基础概率：A 5% · B 25% · C 66% · 空 4%" in text


@pytest.mark.asyncio
class TestDecomposeAndPointsCommands:
    async def test_decompose_index_and_name(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 2, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points
        replies = await _collect(host._lottery_decompose_impl(_Event("道具分解 1")))
        assert replies and "已分解" in replies[0]
        host.cooldown_manager.clear_all()
        replies2 = await _collect(host._lottery_decompose_impl(
            _Event("道具分解 铁剑（C级）", message_id="m2")
        ))
        assert replies2 and "已分解" in replies2[0]
        assert (await db.get_player("g1", "u1")).faith_points == before + 100

    async def test_decompose_multiple_indices(self, ctx):
        """1,2 一次分解两件；整批在同一快照上解析，编号不会错位。"""
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        await db.add_item("g1", "u1", "盾牌", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        replies = await _collect(host._lottery_decompose_impl(_Event("道具分解 1,2")))
        assert replies and replies[0].count("已分解") == 2
        assert (await db.get_player("g1", "u1")).faith_points == before + 100
        assert await db.get_player_items("g1", "u1") == []

    async def test_decompose_multiple_names_and_quantities(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 3, grade="C")
        await db.add_item("g1", "u1", "盾牌", 2, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        replies = await _collect(host._lottery_decompose_impl(
            _Event("道具分解 铁剑*2，盾牌（C级） 1")
        ))
        assert replies and replies[0].count("已分解") == 2
        assert (await db.get_player("g1", "u1")).faith_points == before + 150
        items = {i["item_name"]: i["quantity"] for i in await db.get_player_items("g1", "u1")}
        assert items == {"铁剑": 1, "盾牌": 1}

    async def test_decompose_multiple_invalid_rejects_whole_batch(self, ctx):
        """任一段无效则整批不执行，不扣道具、不返点、不占冷却。"""
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        replies = await _collect(host._lottery_decompose_impl(_Event("道具分解 1,999")))
        assert replies and "没有找到道具" in replies[0]
        assert (await db.get_player("g1", "u1")).faith_points == before
        assert (await db.get_player_items("g1", "u1"))[0]["quantity"] == 1
        assert host.cooldown_manager.check_cooldown("100:lottery_decompose", 1) is True

    async def test_decompose_multiple_insufficient_rolls_back(self, ctx):
        """重复写同一件且合计超库存：整批回滚，不能先扣一部分。"""
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 2, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        replies = await _collect(host._lottery_decompose_impl(
            _Event("道具分解 1*2,1*2")
        ))
        assert replies and "数量必须" in replies[0]
        assert (await db.get_player("g1", "u1")).faith_points == before
        assert (await db.get_player_items("g1", "u1"))[0]["quantity"] == 2

    async def test_decompose_multiple_too_many(self, ctx):
        db, svc, host, player, _ = ctx
        args = ",".join(["1"] * (constants.LOTTERY_MAX_DECOMPOSE_ITEMS + 1))
        replies = await _collect(host._lottery_decompose_impl(_Event(f"道具分解 {args}")))
        assert replies and "最多分解" in replies[0]

    async def test_decompose_cooldown_120s(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 2, grade="C")
        first = await _collect(host._lottery_decompose_impl(_Event("道具分解 1")))
        assert first and "已分解" in first[0]

        second_event = _Event("道具分解 1", message_id="m2")
        second = await _collect(host._lottery_decompose_impl(second_event))
        assert second and "道具分解冷却中" in second[0]
        assert second_event.stopped is True

    async def test_decompose_replay_same_message(self, ctx):
        """同一 message_id 重发多分解：整批回放，不重复扣道具。"""
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        await db.add_item("g1", "u1", "盾牌", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        first = await _collect(host._lottery_decompose_impl(_Event("道具分解 1,2", message_id="same")))
        assert first and first[0].count("已分解") == 2
        host.cooldown_manager.clear_all()
        replay = await _collect(host._lottery_decompose_impl(_Event("道具分解 1,2", message_id="same")))
        assert replay and "未重复扣点" in replay[0]
        assert (await db.get_player("g1", "u1")).faith_points == before + 100
        assert await db.get_player_items("g1", "u1") == []

    async def test_status_block_stops_decompose_without_changes(self, ctx):
        """状态阻断「分解」：拦下分解，不扣道具、不返点、不占冷却。"""
        db, svc, host, player, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        await db.add_status("g1", "u1", "沉默", 2, "lottery_decompose")
        await db.commit()
        replies = await _collect(host._lottery_decompose_impl(_Event("道具分解 1")))
        assert replies and "无法分解" in replies[0]
        assert (await db.get_player("g1", "u1")).faith_points == 10000
        items = await db.get_player_items("g1", "u1")
        assert items and items[0]["quantity"] == 1
        assert host.cooldown_manager.check_cooldown("100:lottery_decompose", 1) is True

    async def test_grant_and_take_by_name(self, ctx):
        db, svc, host, player, _ = ctx
        replies = await _collect(host._grant_faith_points_impl(_Event("赐予信仰点 Bob 1000")))
        assert replies and "已赐予" in replies[0]
        assert (await db.get_player_by_name("g1", "Bob")).faith_points == 1000
        replies2 = await _collect(host._take_faith_points_impl(_Event("扣除信仰点 Bob 400", message_id="m2")))
        assert replies2 and "已扣除" in replies2[0]
        assert (await db.get_player_by_name("g1", "Bob")).faith_points == 600

    async def test_grant_by_at(self, ctx):
        db, svc, host, player, _ = ctx
        event = _Event("赐予信仰点 1000")
        event.at_user_id = "222"
        replies = await _collect(host._grant_faith_points_impl(event))
        assert replies and "已赐予" in replies[0]
        assert (await db.get_player_by_name("g1", "Bob")).faith_points == 1000

    async def test_take_insufficient(self, ctx):
        db, svc, host, player, _ = ctx
        replies = await _collect(host._take_faith_points_impl(_Event("扣除信仰点 Bob 100")))
        assert replies and "不足" in replies[0]
        assert (await db.get_player_by_name("g1", "Bob")).faith_points == 0


@pytest.mark.asyncio
class TestResetRateCommand:
    async def test_requires_confirmation(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 12_500)
        replies = await _collect(host._reset_lottery_rate_impl(_Event("重置抽奖概率")))
        assert replies and "确认请发送：重置抽奖概率 确认" in replies[0]
        assert await db.get_lottery_group_invested("g1") == 12_500

    async def test_confirm_clears_group_keeps_player_state(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 12_500)
        await db.set_lottery_pity("g1", "u1", 5)
        before_points = (await db.get_player("g1", "u1")).faith_points
        replies = await _collect(
            host._reset_lottery_rate_impl(_Event("重置抽奖概率 确认"))
        )
        assert replies and "原 12500 点" in replies[0]
        assert "当前基础概率：A 1% · B 25% · C 70% · 空 4%" in replies[0]
        assert await db.get_lottery_group_invested("g1") == 0
        player_after = await db.get_player("g1", "u1")
        assert player_after.lottery_pity == 5
        assert player_after.faith_points == before_points

    async def test_non_god_denied(self, ctx):
        db, svc, host, player, _ = ctx
        host.is_god = False
        await db.add_lottery_group_invested("g1", 12_500)
        replies = await _collect(
            host._reset_lottery_rate_impl(_Event("重置抽奖概率 确认"))
        )
        assert replies and "唯诸神" in replies[0]
        assert await db.get_lottery_group_invested("g1") == 12_500

    async def test_feature_off_admin_can_reset(self, ctx):
        db, svc, host, player, _ = ctx
        host.config = {"feature_lottery_enabled": False}
        await db.add_lottery_group_invested("g1", 12_500)
        replies = await _collect(
            host._reset_lottery_rate_impl(_Event("重置抽奖概率 确认"))
        )
        assert replies and "原 12500 点" in replies[0]
        assert await db.get_lottery_group_invested("g1") == 0

    async def test_reset_is_group_isolated(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 12_500)
        await db.add_lottery_group_invested("g2", 22_500)
        await _collect(host._reset_lottery_rate_impl(_Event("重置抽奖概率 确认")))
        assert await db.get_lottery_group_invested("g1") == 0
        assert await db.get_lottery_group_invested("g2") == 22_500

    async def test_empty_group_is_rejected(self, ctx):
        db, svc, host, player, _ = ctx
        await db.add_lottery_group_invested("g1", 12_500)
        replies = await _collect(
            host._reset_lottery_rate_impl(
                _Event("重置抽奖概率 确认", group="")
            )
        )
        assert replies == []  # 无群号事件必须静默
        assert await db.get_lottery_group_invested("g1") == 12_500
