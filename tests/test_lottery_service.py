"""道具抽奖 / 信仰点服务层测试。"""

import asyncio
import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder import lottery_messages
from astrbot_plugin_faith_ladder import lottery_service as lottery_service_module
from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.lottery_service import LotteryService
from astrbot_plugin_faith_ladder.models import VALID_FAITHS


def _write_pool(path: Path, complete: bool = True) -> dict:
    data = {}
    n = 0
    for index, faith in enumerate(VALID_FAITHS):
        if not complete and index == len(VALID_FAITHS) - 1:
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
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


class _FakeRandom:
    def __init__(self, rolls=None, pick=0):
        self.rolls = list(rolls) if rolls is not None else [0.5]
        self.pick = pick
        self.calls = 0

    def random(self):
        self.calls += 1
        if len(self.rolls) > 1:
            return self.rolls.pop(0)
        return self.rolls[0]

    def choice(self, seq):
        return seq[self.pick % len(seq)]


@pytest_asyncio.fixture
async def ctx(db_manager, tmp_path):
    pool_path = tmp_path / "lottery_pool.json"
    _write_pool(pool_path)
    svc = LotteryService(db_manager, capacity_getter=lambda: 50, pool_path=pool_path)
    await db_manager.upsert_player("g1", "u1", "Alice")
    await db_manager.update_faith_points("g1", "u1", 10000, "test", "seed")
    return db_manager, svc, pool_path


class TestGradeBoundaries:
    @pytest.mark.parametrize(
        "roll,expected",
        [
            (0.0, "A"), (0.009999, "A"), (0.01, "B"), (0.259999, "B"),
            (0.26, "C"), (0.959999, "C"), (0.960001, None), (0.999999, None),
        ],
    )
    def test_grade_boundaries(self, monkeypatch, roll, expected):
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([roll]))
        assert LotteryService._roll_grade() == expected

    def test_empty_reward_rate_seeded(self, monkeypatch):
        """固定种子 10 万次掷骰，空奖比例应稳定在 4% 附近（±0.4%）。"""
        rng = random.Random(20261212)
        monkeypatch.setattr(
            lottery_service_module, "random", SimpleNamespace(random=rng.random)
        )
        rolls = 100_000
        empty = sum(1 for _ in range(rolls) if LotteryService._roll_grade() is None)
        assert abs(empty / rolls - 0.04) < 0.004


@pytest.mark.asyncio
class TestDraw:
    async def test_pool_complete(self, ctx):
        _, svc, _ = ctx
        state = svc.pool_status()
        assert state.complete is True
        assert state.total == 80
        assert state.counts == {"A": 16, "B": 32, "C": 32}

    async def test_single_draw_charges_and_adds(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert (out.ok, out.code) == (True, "ok")
        assert out.balance == 10000 - constants.LOTTERY_SINGLE_COST
        assert out.pity == 1
        assert out.draws[0].faith == VALID_FAITHS[0]
        assert f"| {VALID_FAITHS[0]}" in out.reply
        assert "保底进度" not in out.reply
        assert "已触发保底" not in out.reply
        items = await db.get_player_items("g1", "u1")
        assert len(items) == 1 and items[0]["grade"] == "C"

    @pytest.mark.parametrize("roll", [0.99, 0.995, 0.999999])
    async def test_four_percent_empty_reward_explicit(self, ctx, monkeypatch, roll):
        """4% 空奖：扣点、计入保底、回复与 payload 都不含保底进度。"""
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([roll]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.ok is True and out.code == "ok"
        assert out.balance == 10000 - constants.LOTTERY_SINGLE_COST
        assert out.pity == 1 and out.forced == 0
        assert out.converted_points == 0
        assert len(out.draws) == 1
        assert out.draws[0].kind == "none"
        assert out.draws[0].grade is None and out.draws[0].faith is None
        assert "什么也没有" in out.reply
        assert "空×1" in out.reply
        assert "保底进度" not in out.reply
        assert "已触发保底" not in out.reply
        assert "保底：" not in out.reply
        assert await db.get_player_items("g1", "u1") == []

        row = (await db.get_recent_draws("g1", "u1"))[0]
        payload = json.loads(row["payload_json"])
        assert payload["draws"][0]["kind"] == "none"
        assert payload["draws"][0]["faith"] is None
        assert payload["pity_after"] == 1

    async def test_empty_draw_still_charges(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.995]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert (out.ok, out.code) == (True, "ok")
        assert out.balance == 10000 - constants.LOTTERY_SINGLE_COST
        assert out.draws[0].kind == "none"
        assert out.pity == 1
        assert await db.get_player_items("g1", "u1") == []

    async def test_pity_forces_a(self, ctx, monkeypatch):
        db, svc, _ = ctx
        await db.set_lottery_pity("g1", "u1", constants.LOTTERY_PITY_LIMIT - 1)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.995]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.ok is True
        assert out.forced == 1
        assert out.pity == 0
        assert out.draws[0].grade == "A"
        player = await db.get_player("g1", "u1")
        assert player.lottery_pity == 0

    async def test_natural_a_resets_pity(self, ctx, monkeypatch):
        db, svc, _ = ctx
        await db.set_lottery_pity("g1", "u1", constants.LOTTERY_PITY_LIMIT - 1)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.0]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.draws[0].grade == "A"
        assert out.forced == 0
        assert out.pity == 0

    async def test_ten_pull_forces_a_on_tenth(self, ctx, monkeypatch):
        _, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.995] * 10))
        out = await svc.draw("g1", "u1", "Alice", 10, request_id="m1")
        assert out.ok is True
        assert out.balance == 10000 - constants.LOTTERY_TEN_COST
        assert out.forced == 1
        assert out.pity == 0
        assert [d.grade for d in out.draws].count("A") == 1
        assert out.reply.count("已触发保底") == 1
        assert "空×9" in out.reply and "A×1" in out.reply
        assert "保底进度" not in out.reply
        assert "保底：" not in out.reply
        forced_draw = next(d for d in out.draws if d.forced)
        assert forced_draw.faith == VALID_FAITHS[0]
        assert f"{forced_draw.item_name}（A级）| {forced_draw.faith}" in out.reply

    @pytest.mark.parametrize("roll", [0.99, 0.995, 0.999999])
    async def test_empty_ten_pull_first_nine_then_forced(
        self, ctx, monkeypatch, roll
    ):
        """十连前 9 抽空奖，第 10 抽触发保底；只回一次触发提示。"""
        _, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([roll] * 10))
        out = await svc.draw("g1", "u1", "Alice", 10, request_id="m1")
        assert out.ok is True
        assert out.forced == 1
        assert [d.kind for d in out.draws[:9]] == ["none"] * 9
        assert out.draws[9].kind == "item" and out.draws[9].grade == "A"
        assert out.reply.count("已触发保底") == 1
        assert "空×9" in out.reply and "A×1" in out.reply
        assert "保底进度" not in out.reply
        assert "保底：" not in out.reply

    async def test_reply_title_includes_player_name(self, ctx, monkeypatch):
        _, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.reply.startswith("【道具抽奖 · 单抽】Alice\n")
        out10 = await svc.draw("g1", "u1", "Alice", 10, request_id="m2")
        assert out10.reply.startswith("【道具抽奖 · 十连】Alice\n")

    async def test_insufficient_points_message_has_player_name(self, ctx, monkeypatch):
        db, svc, _ = ctx
        await db.update_faith_points("g1", "u1", -9900, "test", "drain")
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.code == "insufficient"
        assert "信仰点不足" in out.reply and "Alice" in out.reply
        assert str(constants.LOTTERY_SINGLE_COST) in out.reply

    async def test_insufficient_points_zero_write(self, ctx, monkeypatch):
        db, svc, _ = ctx
        await db.update_faith_points("g1", "u1", -9900, "test", "drain")
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.code == "insufficient"
        assert await db.get_player_items("g1", "u1") == []
        player = await db.get_player("g1", "u1")
        assert player.faith_points == 100

    async def test_pool_incomplete_no_charge(self, db_manager, tmp_path, monkeypatch):
        pool_path = tmp_path / "lottery_pool.json"
        _write_pool(pool_path, complete=False)
        svc = LotteryService(db_manager, capacity_getter=lambda: 50, pool_path=pool_path)
        await db_manager.upsert_player("g1", "u1", "Alice")
        await db_manager.update_faith_points("g1", "u1", 1000, "test", "seed")
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.code in ("pool_incomplete", "pool_invalid")
        assert (await db_manager.get_player("g1", "u1")).faith_points == 1000

    async def test_capacity_full_converts(self, db_manager, tmp_path, monkeypatch):
        pool_path = tmp_path / "lottery_pool.json"
        data = _write_pool(pool_path)
        svc = LotteryService(db_manager, capacity_getter=lambda: 1, pool_path=pool_path)
        await db_manager.upsert_player("g1", "u1", "Alice")
        await db_manager.update_faith_points("g1", "u1", 10000, "test", "seed")
        first = data["诞育"]["C"][0]
        second = data["诞育"]["C"][1]
        await db_manager.add_item("g1", "u1", first, 1, grade="C")
        # 选 C 池第二件；第一件已占满容量，新种类被折算
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5], pick=1))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.ok is True
        assert out.converted_points == constants.DECOMPOSE_VALUES["C"]
        assert out.balance == 10000 - constants.LOTTERY_SINGLE_COST + constants.DECOMPOSE_VALUES["C"]
        items = await db_manager.get_player_items("g1", "u1")
        assert len(items) == 1, "被拒的新种类不应落库"
        assert "折算" in out.reply

    async def test_capacity_full_existing_stacks(self, db_manager, tmp_path, monkeypatch):
        pool_path = tmp_path / "lottery_pool.json"
        data = _write_pool(pool_path)
        svc = LotteryService(db_manager, capacity_getter=lambda: 1, pool_path=pool_path)
        await db_manager.upsert_player("g1", "u1", "Alice")
        await db_manager.update_faith_points("g1", "u1", 10000, "test", "seed")
        first = data["诞育"]["C"][0]
        await db_manager.add_item("g1", "u1", first, 1, grade="C")
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5], pick=0))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        assert out.ok is True
        assert out.converted_points == 0
        items = await db_manager.get_player_items("g1", "u1")
        assert len(items) == 1 and items[0]["quantity"] == 2

    async def test_replay_same_request_id(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        first = await svc.draw("g1", "u1", "Alice", 1, request_id="same")
        second = await svc.draw("g1", "u1", "Alice", 1, request_id="same")
        assert second.code == "replay"
        assert "未重复扣点" in second.reply
        assert (await db.get_player("g1", "u1")).faith_points == first.balance

    async def test_cancelled_rolls_back(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))

        async def boom(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(db, "add_items_capped", boom)
        with pytest.raises(asyncio.CancelledError):
            await svc.draw("g1", "u1", "Alice", 1, request_id="m1")
        player = await db.get_player("g1", "u1")
        assert player.faith_points == 10000
        assert player.lottery_pity == 0
        assert await db.get_player_items("g1", "u1") == []
        assert await db.get_recent_draws("g1", "u1") == []

    async def test_add_items_uses_one_snapshot(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5] * 10))
        calls = {"n": 0}
        original = db.get_player_items

        async def counting(*args, **kwargs):
            calls["n"] += 1
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "get_player_items", counting)
        out = await svc.draw("g1", "u1", "Alice", 10, request_id="m1")
        assert out.ok is True
        assert calls["n"] == 1


@pytest.mark.asyncio
class TestDecomposeAndPoints:
    async def test_decompose_index_and_name(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 2, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points
        out = await svc.decompose("g1", "u1", "Alice", index=1, quantity=1)
        assert out.ok is True and out.points == constants.DECOMPOSE_VALUES["C"]
        assert (await db.get_player("g1", "u1")).faith_points == before + 50
        out2 = await svc.decompose("g1", "u1", "Alice", raw_name="铁剑（C级）", quantity=1)
        assert out2.ok is True
        assert await db.get_player_items("g1", "u1") == []

    async def test_decompose_high_grade_temporary_200(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "半神器", 1, grade="SSS")
        before = (await db.get_player("g1", "u1")).faith_points
        out = await svc.decompose("g1", "u1", "Alice", raw_name="半神器（SSS级）", quantity=1)
        assert out.ok is True
        assert (await db.get_player("g1", "u1")).faith_points == before + 200

    async def test_decompose_no_grade_rejected(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1)
        out = await svc.decompose("g1", "u1", "Alice", raw_name="铁剑", quantity=1)
        assert out.ok is False
        assert out.code == "unsupported_grade"
        assert await db.get_player_items("g1", "u1")

    async def test_decompose_negative_quantity_rejected(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        out = await svc.decompose("g1", "u1", "Alice", index=1, quantity=-3)
        assert out.ok is False
        assert await db.get_player_items("g1", "u1")

    async def test_decompose_many_success(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        await db.add_item("g1", "u1", "盾牌", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        out = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 1), (2, None, 1)]
        )
        assert out.ok is True
        assert out.points == 100
        assert (await db.get_player("g1", "u1")).faith_points == before + 100
        assert out.reply.count("已分解") == 2
        assert await db.get_player_items("g1", "u1") == []

    async def test_decompose_many_duplicate_target_aggregates(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 3, grade="C")

        out = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 1), (1, None, 2)]
        )
        assert out.ok is True
        assert out.points == 150
        assert await db.get_player_items("g1", "u1") == []

    async def test_decompose_many_invalid_index_is_atomic(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        out = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 1), (999, None, 1)]
        )
        assert out.ok is False and out.code == "not_found"
        assert (await db.get_player("g1", "u1")).faith_points == before
        assert (await db.get_player_items("g1", "u1"))[0]["quantity"] == 1

    async def test_decompose_many_insufficient_is_atomic(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 2, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        out = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 2), (1, None, 2)]
        )
        assert out.ok is False and out.code == "bad_quantity"
        assert (await db.get_player("g1", "u1")).faith_points == before
        assert (await db.get_player_items("g1", "u1"))[0]["quantity"] == 2

    async def test_decompose_many_balance_cap_is_atomic(self, ctx):
        db, svc, _ = ctx
        player = await db.get_player("g1", "u1")
        await db.update_faith_points(
            "g1", "u1",
            constants.FAITH_POINTS_MAX_BALANCE - int(player.faith_points or 0),
            "test", "cap",
        )
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")

        out = await svc.decompose_many("g1", "u1", "Alice", [(1, None, 1)])
        assert out.ok is False and out.code == "limit"
        assert (await db.get_player_items("g1", "u1"))[0]["quantity"] == 1

    async def test_decompose_many_replay(self, ctx):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        before = (await db.get_player("g1", "u1")).faith_points

        first = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 1)], request_id="same"
        )
        assert first.ok is True
        again = await svc.decompose_many(
            "g1", "u1", "Alice", [(1, None, 1)], request_id="same"
        )
        assert again.ok is True and again.code == "replay"
        assert (await db.get_player("g1", "u1")).faith_points == before + 50

    async def test_decompose_many_remove_failure_rolls_back(self, ctx, monkeypatch):
        db, svc, _ = ctx
        await db.add_item("g1", "u1", "铁剑", 1, grade="C")
        await db.add_item("g1", "u1", "盾牌", 1, grade="C")
        # 先提交测试数据：transaction() 的回滚不应把 setup 一起撤掉
        await db.commit()
        before = (await db.get_player("g1", "u1")).faith_points

        original = db.remove_item
        calls = {"n": 0}

        async def failing(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                return False
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "remove_item", failing)
        with pytest.raises(RuntimeError):
            await svc.decompose_many(
                "g1", "u1", "Alice", [(1, None, 1), (2, None, 1)]
            )

        # 第一件已扣的也要回滚
        items = {i["item_name"]: i["quantity"] for i in await db.get_player_items("g1", "u1")}
        assert items == {"铁剑": 1, "盾牌": 1}
        assert (await db.get_player("g1", "u1")).faith_points == before

    async def test_decompose_many_too_many(self, ctx):
        db, svc, _ = ctx
        out = await svc.decompose_many(
            "g1", "u1", "Alice",
            [(1, None, 1)] * (constants.LOTTERY_MAX_DECOMPOSE_ITEMS + 1),
        )
        assert out.ok is False and out.code == "too_many"

    async def test_grant_and_take(self, ctx):
        db, svc, _ = ctx
        out = await svc.grant_points("g1", "u1", "Alice", 1000, "admin", request_id="g1")
        assert out.ok is True and out.balance == 11000
        out2 = await svc.take_points("g1", "u1", "Alice", 400, "admin", request_id="t1")
        assert out2.ok is True and out2.balance == 10600
        out3 = await svc.take_points("g1", "u1", "Alice", 1000000, "admin", request_id="t2")
        assert out3.code == "insufficient"
        assert (await db.get_player("g1", "u1")).faith_points == 10600

    async def test_admin_delta_cap(self, ctx):
        _, svc, _ = ctx
        out = await svc.grant_points(
            "g1", "u1", "Alice",
            constants.FAITH_POINTS_MAX_ADMIN_DELTA + 1, "admin",
        )
        assert out.code == "bad_amount"


@pytest.mark.asyncio
class TestRestartRecord:
    async def test_record_survives_reopen(self, temp_data_dir, monkeypatch):
        pool_path = temp_data_dir / "lottery_pool.json"
        _write_pool(pool_path)
        db = DatabaseManager(temp_data_dir)
        await db.initialize()
        await db.upsert_player("g1", "u1", "Alice")
        await db.update_faith_points("g1", "u1", 10000, "test", "seed")
        svc = LotteryService(db, capacity_getter=lambda: 50, pool_path=pool_path)
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id="restart")
        assert out.ok is True
        await db.close()

        db2 = DatabaseManager(temp_data_dir)
        await db2.initialize()
        rows = await db2.get_recent_draws("g1", "u1")
        assert len(rows) == 1
        assert "道具抽奖" in rows[0]["reply_text"]
        player = await db2.get_player("g1", "u1")
        assert player.faith_points == out.balance
        await db2.close()

    async def test_no_message_id_still_draws(self, ctx, monkeypatch):
        db, svc, _ = ctx
        monkeypatch.setattr(lottery_service_module, "random", _FakeRandom([0.5]))
        out = await svc.draw("g1", "u1", "Alice", 1, request_id=None)
        assert out.ok is True
        rows = await db.get_recent_draws("g1", "u1")
        assert len(rows) == 1


class TestLegacyReplySanitize:
    """旧记录里的保底进度/触发标记不能再用旧口径展示给玩家。"""

    OLD_FORCED = (
        "【道具抽奖 · 单抽】\n"
        "消耗 160 信仰点（余额 9840）\n"
        "1. 旧剑（A级）（保底触发）\n"
        "合计：A×1、B×0、C×0、空×0\n"
        "保底：第 10 抽触发，获得 A 级道具。\n"
        "道具具体效果请寻找对应神明确认。"
    )

    def test_forced_old_reply_is_cleaned_and_marked_once(self):
        payload = json.dumps({"draws": [{"forced": True}]})
        text = lottery_messages.sanitize_player_reply(self.OLD_FORCED, payload)
        assert "保底进度" not in text
        assert "保底：" not in text
        assert "（保底触发）" not in text
        assert text.count("已触发保底") == 1
        assert text.splitlines()[-2:] == [
            "已触发保底", lottery_messages.DRAW_FOOTER
        ]
        assert lottery_messages.DRAW_FOOTER in text
        assert "道具具体效果请寻找对应神明确认。" not in text

    def test_non_forced_old_reply_loses_progress_without_trigger(self):
        old = self.OLD_FORCED.replace(
            "1. 旧剑（A级）（保底触发）", "1. 旧剑（A级）"
        ).replace(
            "保底：第 10 抽触发，获得 A 级道具。", "保底进度：4/10"
        )
        text = lottery_messages.sanitize_player_reply(
            old, json.dumps({"draws": [{"forced": False}]})
        )
        assert "保底" not in text
        assert "旧剑（A级）" in text
        assert text.endswith(lottery_messages.DRAW_FOOTER)

    def test_new_reply_is_unchanged(self):
        payload = json.dumps({"draws": [{"forced": True}]})
        new = (
            "【道具抽奖 · 单抽】\n"
            "1. 新剑（A级）| 战争\n"
            "合计：A×1、B×0、C×0、空×0\n"
            "已触发保底\n"
            + lottery_messages.DRAW_FOOTER
        )
        assert lottery_messages.sanitize_player_reply(new, payload) == new

    def test_record_and_replay_use_sanitizer(self):
        payload = json.dumps({"draws": [{"forced": True}]})
        row = {
            "created_at": "2026-12-12 00:00:00",
            "reply_text": self.OLD_FORCED,
            "payload_json": payload,
        }
        record = lottery_messages.format_record(row)
        replay = lottery_messages.format_replay(
            row["reply_text"], row["payload_json"]
        )
        for text in (record, replay):
            assert "保底进度" not in text
            assert "（保底触发）" not in text
            assert text.count("已触发保底") == 1
            assert lottery_messages.DRAW_FOOTER in text
