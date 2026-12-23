"""
QQ 群管保护：白名单（诸神）成员不可被禁言或踢出。

保护已从「群主/群管理员角色」改为「DB 白名单」：命中时提示
`无法禁言【信仰】` / `无法踢出【信仰】`，未设置信仰显示 `未设定`；
白名单查询异常 fail-closed 跳过目标；非数字目标（@全体成员 qq="all"）跳过。
"""

import pytest


@pytest.fixture(autouse=True)
def _astrbot_stub(stubbed_astrbot, monkeypatch):
    """qq_admin_handle 模块级依赖 astrbot，本文件每个用例都要能导入它。

    本地 _At 与桩的 At 类身份不同（桩每个用例重建，模块已缓存旧类），
    这里把 get_ats 换成按本地 _At 取 qq（排除机器人自身），与真实实现同语义。
    """
    from astrbot_plugin_faith_ladder import qq_admin_handle

    def _get_ats(event):
        self_id = str(event.get_self_id())
        return [str(seg.qq) for seg in event.get_messages() if isinstance(seg, _At) and str(seg.qq) != self_id]

    monkeypatch.setattr(qq_admin_handle, "get_ats", _get_ats)
    return stubbed_astrbot


class _Plain:
    def __init__(self, text):
        self.text = text


class _At:
    def __init__(self, qq):
        self.qq = qq


class _Bot:
    def __init__(self):
        self.bans = []
        self.kicks = []
        self._members = {}

    async def set_group_ban(self, group_id=None, user_id=None, duration=None):
        self.bans.append((user_id, duration))

    async def set_group_kick(self, group_id=None, user_id=None, reject_add_request=False):
        self.kicks.append(user_id)

    async def get_group_member_info(self, group_id=None, user_id=None):
        return self._members.get(str(user_id), {})


class _Event:
    def __init__(self, text="", segments=(), bot=None, self_id="1"):
        self.message_str = text
        self._segments = list(segments)
        self.bot = bot
        self.stopped = False
        self._self_id = self_id

    def get_messages(self):
        return self._segments

    def get_self_id(self):
        return self._self_id

    def get_sender_id(self):
        return "555"

    def get_group_id(self):
        return "100"

    def plain_result(self, text):
        return text

    def stop_event(self):
        self.stopped = True


def _handler(*, whitelisted=(), faiths=None, whitelist_error=False, perm=True, get_faith_error=False):
    from astrbot_plugin_faith_ladder.qq_admin_handle import QQAdminHandler

    async def check_perm(uid):
        return perm

    def is_admin(event):
        return False

    faiths = faiths or {}

    async def get_faith(uid):
        if get_faith_error:
            raise RuntimeError("faith lookup failed")
        return faiths.get(str(uid))

    async def is_whitelisted(uid):
        if whitelist_error:
            raise RuntimeError("db down")
        return str(uid) in {str(x) for x in whitelisted}

    handler = QQAdminHandler(
        check_perm_fn=check_perm,
        check_admin_fn=is_admin,
        get_faith_fn=get_faith,
        is_whitelisted_fn=is_whitelisted,
    )

    async def member_info(event, uid):
        return event.bot._members.get(str(uid), {})

    handler._get_member_info = member_info
    return handler


class TestWhitelistBanProtection:
    async def test_whitelisted_target_is_blocked_with_faith(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三", "role": "member"}
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        replies = [r async for r in _handler(whitelisted=["777"], faiths={"777": "繁荣"}).handle_ban(event)]
        assert replies == ["张三 — 无法禁言【繁荣】"]
        assert bot.bans == []
        assert event.stopped is True

    async def test_whitelisted_without_faith_falls_back_to_unset(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        replies = [r async for r in _handler(whitelisted=["777"]).handle_ban(event)]
        assert replies == ["张三 — 无法禁言【未设定】"]
        assert bot.bans == []

    async def test_non_whitelisted_owner_can_now_be_banned(self):
        """角色保护已移除：群主/管理员不在白名单时可正常禁言。"""
        bot = _Bot()
        bot._members["777"] = {"card": "群主", "role": "owner"}
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        replies = [r async for r in _handler().handle_ban(event)]
        assert bot.bans == [(777, 60)]
        assert all("无法禁言" not in r for r in replies)  # 没有白名单拦截提示

    async def test_mixed_targets_block_only_whitelisted(self):
        bot = _Bot()
        bot._members["777"] = {"card": "诸神"}
        bot._members["888"] = {"card": "路人"}
        event = _Event(
            text="禁言 60 ",
            segments=[_Plain("禁言 60"), _At("777"), _At("888")],
            bot=bot,
        )
        replies = [r async for r in _handler(whitelisted=["777"], faiths={"777": "死亡"}).handle_ban(event)]
        assert "诸神 — 无法禁言【死亡】" in replies[0]
        assert bot.bans == [(888, 60)]

    async def test_whitelist_query_failure_skips_target(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        replies = [r async for r in _handler(whitelist_error=True).handle_ban(event)]
        assert "白名单保护查询失败" in replies[0]
        assert bot.bans == []

    async def test_faith_lookup_failure_fails_closed_to_protected(self):
        """白名单已命中但信仰读取失败时仍保护，显示未设定。"""
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        replies = [r async for r in _handler(whitelisted=["777"], get_faith_error=True).handle_ban(event)]
        assert replies == ["张三 — 无法禁言【未设定】"]
        assert bot.bans == []

    async def test_without_whitelist_callback_no_protection(self):
        from astrbot_plugin_faith_ladder.qq_admin_handle import QQAdminHandler

        async def allow(uid):
            return True

        def allow_admin(event):
            return True

        handler = QQAdminHandler(check_perm_fn=allow, check_admin_fn=allow_admin)

        async def member_info(event, uid):
            return {"card": "张三"}

        handler._get_member_info = member_info
        bot = _Bot()
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60"), _At("777")], bot=bot)
        _ = [r async for r in handler.handle_ban(event)]
        assert bot.bans == [(777, 60)]

    async def test_non_digit_target_like_at_all_is_skipped(self, monkeypatch):
        from astrbot_plugin_faith_ladder import qq_admin_handle

        monkeypatch.setattr(qq_admin_handle, "get_ats", lambda event: ["all"])
        bot = _Bot()
        event = _Event(text="禁言 60 ", segments=[_Plain("禁言 60 ")], bot=bot)
        replies = [r async for r in _handler().handle_ban(event)]
        assert replies == ["请 @ 要禁言的用户。"]
        assert bot.bans == []


class TestWhitelistKickProtection:
    async def test_whitelisted_target_is_blocked_with_faith(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="踢人", segments=[_At("777")], bot=bot)
        dropped = []

        async def drop(group_id, qq):
            dropped.append((group_id, qq))

        handler = _handler(whitelisted=["777"], faiths={"777": "时间"})
        handler._drop_member = drop
        replies = [r async for r in handler.handle_kick(event)]
        assert replies == ["张三 — 无法踢出【时间】"]
        assert bot.kicks == []
        assert dropped == []

    async def test_whitelisted_without_faith_falls_back_to_unset(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="踢人", segments=[_At("777")], bot=bot)
        replies = [r async for r in _handler(whitelisted=["777"]).handle_kick(event)]
        assert replies == ["张三 — 无法踢出【未设定】"]
        assert bot.kicks == []

    async def test_non_whitelisted_owner_can_now_be_kicked(self):
        bot = _Bot()
        bot._members["777"] = {"card": "群主", "role": "owner"}
        event = _Event(text="踢人", segments=[_At("777")], bot=bot)
        replies = [r async for r in _handler().handle_kick(event)]
        assert bot.kicks == [777]
        assert all("无法踢出" not in r for r in replies)

    async def test_mixed_targets_block_only_whitelisted_and_drop_only_kicked(self):
        bot = _Bot()
        bot._members["777"] = {"card": "诸神"}
        bot._members["888"] = {"card": "路人"}
        event = _Event(text="踢人", segments=[_At("777"), _At("888")], bot=bot)
        dropped = []

        async def drop(group_id, qq):
            dropped.append((group_id, qq))

        handler = _handler(whitelisted=["777"], faiths={"777": "秩序"})
        handler._drop_member = drop
        replies = [r async for r in handler.handle_kick(event)]
        assert "诸神 — 无法踢出【秩序】" in replies[0]
        assert bot.kicks == [888]
        assert dropped == [("100", "888")]

    async def test_whitelist_query_failure_skips_kick(self):
        bot = _Bot()
        bot._members["777"] = {"card": "张三"}
        event = _Event(text="踢人", segments=[_At("777")], bot=bot)
        replies = [r async for r in _handler(whitelist_error=True).handle_kick(event)]
        assert "白名单保护查询失败" in replies[0]
        assert bot.kicks == []


class TestListenerRegistration:
    def test_group_member_change_uses_event_message_type_decorator(self):
        """真实宿主没有 Context.register_event_handler，监听必须走过滤器装饰器。"""
        from pathlib import Path

        src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        assert "@filter.event_message_type(filter.EventMessageType.ALL)" in src
        assert "self.context.register_event_handler" not in src

    async def test_normal_message_does_not_side_effect_group_change_handler(self, stubbed_astrbot):
        from astrbot_plugin_faith_ladder.main import FaithLadderPlugin, Context

        p = FaithLadderPlugin(Context(), {"admin_ids": ["999"], "auto_whitelist_group": "100"})
        try:
            await p.initialize()
            event = _Event(text="普通消息", segments=[_Plain("普通消息")])
            event.message_obj = type("MO", (), {"raw_message": {"post_type": "message"}})()
            await p._group_member_change_impl(event)
            assert await p.db_manager.get_pending_whitelist() == []
        finally:
            await p.terminate()
