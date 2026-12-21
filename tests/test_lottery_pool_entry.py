"""「抽奖录入」奖池单条替换：服务层与指令层测试。

只组合需要的 mixin + 假 event，真实走临时 SQLite 与临时奖池文件。
"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.config import ConfigMixin
from astrbot_plugin_faith_ladder.commands.gate import GateMixin
from astrbot_plugin_faith_ladder.commands.lottery import LotteryCommandsMixin
from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.lottery_service import LotteryService
from astrbot_plugin_faith_ladder.models import VALID_FAITHS
from astrbot_plugin_faith_ladder.text_utils import extract_args


def _pool_dict():
    data = {"_说明": "保留我"}
    n = 0
    for faith in VALID_FAITHS:
        groups = {}
        for grade, count in (("C", 2), ("B", 2), ("A", 1)):
            names = []
            for _ in range(count):
                n += 1
                names.append(f"{faith}{grade}{n}")
            groups[grade] = names
        data[faith] = groups
    return data


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class _Event:
    def __init__(self, text, group="g1", sender="100", message_id="m1"):
        self.message_str = text
        self._sender = sender
        self.message_obj = SimpleNamespace(group_id=group, message_id=message_id)
        self.results = []
        self.stopped = False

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
    def __init__(self, db, service):
        self.db_manager = db
        self.lottery_service = service
        self.config = {}
        self.is_admin = True
        self.gate_result = (False, None)

    def _get_group_id(self, event):
        return event.message_obj.group_id

    async def _gate(self, event, action=None):
        # 与真实 GateMixin 一致：空群号静默拦截
        if not self._get_group_id(event):
            return True, None
        return self.gate_result

    def _is_super_admin(self, event):
        return self.is_admin

    def _stop_event_quietly(self, event):
        event.stop_event()


async def _collect(agen):
    return [item async for item in agen]


@pytest_asyncio.fixture
async def ctx(db_manager, tmp_path):
    path = tmp_path / "lottery_pool.json"
    data = _pool_dict()
    _write(path, data)
    svc = LotteryService(db_manager, capacity_getter=lambda: 50, pool_path=path)
    host = _Host(db_manager, svc)
    return db_manager, svc, host, path, data


# ── 服务层 ──


@pytest.mark.asyncio
class TestPoolReplaceItem:
    async def test_replace_a_slot(self, ctx):
        db, svc, host, path, _ = ctx
        old = svc.pool_status().by_grade["A"][0]["name"]
        result = svc.pool_replace_item("诞育", "A", ["新神兵"])
        assert result["ok"] is True
        assert result["changes"] == [(old, "新神兵")]
        assert result["total"] == 80
        assert Path(result["backup"]).exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["_说明"] == "保留我"
        assert data["诞育"]["A"] == ["新神兵"]
        # 未改动道具保留
        assert data["繁荣"]["C"] == _pool_dict()["繁荣"]["C"]

    async def test_replace_a_with_explicit_index(self, ctx):
        db, svc, host, path, _ = ctx
        result = svc.pool_replace_item("诞育", "A", ["新A"], index=1)
        assert result["ok"] is True
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["A"] == ["新A"]

    async def test_replace_b_by_index(self, ctx):
        db, svc, host, path, _ = ctx
        result = svc.pool_replace_item("诞育", "B", ["新B2"], index=2)
        assert result["ok"] is True
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["诞育"]["B"][0] == _pool_dict()["诞育"]["B"][0]
        assert data["诞育"]["B"][1] == "新B2"

    async def test_replace_c_whole_group(self, ctx):
        db, svc, host, path, _ = ctx
        result = svc.pool_replace_item("诞育", "C", ["新C1", "新C2"])
        assert result["ok"] is True
        assert len(result["changes"]) == 2
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["C"] == ["新C1", "新C2"]

    async def test_cache_invalidated_immediately(self, ctx):
        db, svc, host, path, _ = ctx
        before = svc.pool_status()
        assert any(i["name"] == before.by_grade["A"][0]["name"] for i in before.items)
        svc.pool_replace_item("诞育", "A", ["新A"])
        after = svc.pool_status()
        assert any(i["name"] == "新A" for i in after.items)
        assert all(i["name"] != before.by_grade["A"][0]["name"] for i in after.items)

    async def test_invalid_name_rejected_file_unchanged(self, ctx):
        db, svc, host, path, _ = ctx
        original = path.read_text(encoding="utf-8")
        result = svc.pool_replace_item("诞育", "A", ["铁 剑"])
        assert result["ok"] is False and "非法道具名" in result["error"]
        assert path.read_text(encoding="utf-8") == original

    async def test_duplicate_name_rejected(self, ctx):
        db, svc, host, path, _ = ctx
        other = _pool_dict()["繁荣"]["C"][0]
        original = path.read_text(encoding="utf-8")
        result = svc.pool_replace_item("诞育", "A", [other])
        assert result["ok"] is False and "重复" in result["error"]
        assert path.read_text(encoding="utf-8") == original

    async def test_wrong_count_rejected(self, ctx):
        db, svc, host, path, _ = ctx
        result = svc.pool_replace_item("诞育", "B", ["只有一个"])
        assert result["ok"] is False and "需要 2 个名字" in result["error"]

    async def test_bad_index_rejected(self, ctx):
        db, svc, host, path, _ = ctx
        result = svc.pool_replace_item("诞育", "B", ["新B"], index=3)
        assert result["ok"] is False and "1-2" in result["error"]

    async def test_incomplete_pool_rejected(self, ctx):
        db, svc, host, path, _ = ctx
        data = _pool_dict()
        data["繁荣"] = {"C": [], "B": [], "A": []}
        _write(path, data)
        result = svc.pool_replace_item("诞育", "A", ["新A"])
        assert result["ok"] is False and "未配置完整" in result["error"]

    async def test_backup_retention_keeps_five(self, ctx):
        db, svc, host, path, _ = ctx
        for i in range(8):
            result = svc.pool_replace_item("诞育", "A", [f"新A{i}"])
            assert result["ok"] is True
        backups = list((path.parent / "backups").glob("lottery_pool_backup_*.json"))
        assert len(backups) == constants.LOTTERY_POOL_BACKUP_KEEP

    async def test_backup_failure_aborts_without_write(self, ctx, monkeypatch):
        db, svc, host, path, _ = ctx
        original = path.read_text(encoding="utf-8")

        def boom():
            raise OSError("disk full")

        monkeypatch.setattr(svc, "_backup_pool_file", boom)
        result = svc.pool_replace_item("诞育", "A", ["新A"])
        assert result["ok"] is False and "写入失败" in result["error"]
        assert path.read_text(encoding="utf-8") == original


# ── 指令层 ──


@pytest.mark.asyncio
class TestPoolEntryCommand:
    async def test_usage_without_args(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入")))
        assert replies and "用法：抽奖录入" in replies[0]

    async def test_single_replace_works(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入 诞育 A 新名")))
        assert replies and "已更新奖池" in replies[0]
        assert "新名" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["A"] == ["新名"]

    async def test_replace_b_by_position(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(
            host._pool_entry_impl(_Event("抽奖录入 诞育 B 1 位置名"))
        )
        assert replies and "已更新奖池" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["B"][0] == "位置名"

    async def test_replace_b_whole_group(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(
            host._pool_entry_impl(_Event("抽奖录入 诞育 B 名一 名二"))
        )
        assert replies and "已更新奖池" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["B"] == ["名一", "名二"]

    async def test_fullwidth_position(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(
            host._pool_entry_impl(_Event("抽奖录入 诞育 B ２ 全角位"))
        )
        assert replies and "已更新奖池" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["B"][1] == "全角位"

    async def test_alias_works(self, ctx):
        db, svc, host, path, _ = ctx
        replies = await _collect(host._pool_entry_impl(_Event("替换抽奖库 诞育 A 别名")))
        assert replies and "已更新奖池" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["A"] == ["别名"]

    async def test_non_admin_denied(self, ctx):
        db, svc, host, path, _ = ctx
        host.is_admin = False
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入 诞育 A 新名")))
        assert replies and "唯诸神" in replies[0]

    async def test_non_admin_feature_off_silent(self, ctx):
        db, svc, host, path, _ = ctx
        host.is_admin = False
        host.config = {"feature_lottery_enabled": False}
        event = _Event("抽奖录入 诞育 A 新名")
        replies = await _collect(host._pool_entry_impl(event))
        assert replies == []
        assert event.stopped is True

    async def test_admin_feature_off_still_works(self, ctx):
        db, svc, host, path, _ = ctx
        host.config = {"feature_lottery_enabled": False}
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入 诞育 A 新名")))
        assert replies and "已更新奖池" in replies[0]

    async def test_empty_group_silent(self, ctx):
        db, svc, host, path, _ = ctx
        event = _Event("抽奖录入 诞育 A 新名", group="")
        replies = await _collect(host._pool_entry_impl(event))
        assert replies == []

    async def test_at_char_in_name_not_stripped(self, ctx):
        """道具名含 @ 不应被提及剥离删掉（直接读 message_str 原文）。"""
        db, svc, host, path, _ = ctx
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入 诞育 A 神@兵")))
        assert replies and "已更新奖池" in replies[0]
        assert json.loads(path.read_text(encoding="utf-8"))["诞育"]["A"] == ["神@兵"]

    async def test_invalid_name_no_write(self, ctx):
        db, svc, host, path, _ = ctx
        original = path.read_text(encoding="utf-8")
        replies = await _collect(
            host._pool_entry_impl(_Event("抽奖录入 诞育 A 铁剑（C级）"))
        )
        assert replies and "非法道具名" in replies[0]
        assert path.read_text(encoding="utf-8") == original

    async def test_whitespace_name_rejected_without_write(self, ctx):
        """含空格的名字无法作为单个 token 传入：按数量/用法错误拒绝且不写盘。"""
        db, svc, host, path, _ = ctx
        original = path.read_text(encoding="utf-8")
        replies = await _collect(host._pool_entry_impl(_Event("抽奖录入 诞育 A 铁 剑")))
        assert replies and path.read_text(encoding="utf-8") == original
