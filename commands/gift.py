"""
道具赠送（赠送/接受/拒绝）。

实现体所在模块：`@filter.command` 装饰器与指令注册保留在 main.py。
AstrBot 只扫描插件类自身的方法来注册指令，装饰器放进 mixin 会被沿 MRO
重复扫到，导致重复注册并中断后续指令的注册（约定见 commands/__init__.py）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.shared import resolve_at_target
from astrbot_plugin_faith_ladder.messages import GIFT_SEND_COOLDOWN_MSG
from astrbot_plugin_faith_ladder.text_utils import CQ_CODE_RE



class GiftCommandsMixin:
    """道具赠送（赠送/接受/拒绝）。"""

    async def _gift_item_impl(self, event: "AstrMessageEvent"):
        """赠送道具。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, "gift_send")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)

        # 发送方 = 自己（强制 QQ 绑定鉴权）
        sender_player = await self._resolve_self_player(event)
        if not sender_player:
            yield event.plain_result(
                "未绑定 QQ，无法赠送道具（请让诸神「绑定QQ @你」）。"
            )
            return
        sender_name = sender_player.player_name

        args = self._get_args(event, "赠送道具")
        gift_usage = "用法：赠送道具 <接收方> <道具名> [数量]"

        # @ 目标支持：_get_args 已剥掉 @ 文本，剩余整段就是道具参数
        has_at, at_receiver, at_error = await resolve_at_target(self, event, group_id)
        if at_error:
            yield event.plain_result(at_error)
            return

        if has_at:
            receiver_name = at_receiver.player_name
            receiver_player = at_receiver
            item_args = args.strip()
            if not item_args:
                yield event.plain_result(gift_usage)
                return
        else:
            if not args:
                yield event.plain_result(gift_usage)
                return

            parts = args.split(None, 1)
            if len(parts) < 2:
                yield event.plain_result(gift_usage)
                return

            receiver_name, item_args = parts[0], parts[1].strip()
            receiver_player = await self.db_manager.get_player_by_name(group_id, receiver_name)

        # 解析道具（只支持一种）
        try:
            items = self._parse_item_args(item_args)
        except ValueError as e:
            yield event.plain_result(f"道具格式有误：{e}")
            return
        if not items:
            yield event.plain_result("未指定有效道具。")
            return
        if len(items) > 1:
            # 此前会静默丢弃除第一件以外的道具，玩家以为都送出去了
            yield event.plain_result("一次只能赠送一种道具。")
            return

        item_raw, quantity = items[0]

        # 查找接收方（@ 路径已按 @ 解析出接收方）
        if not has_at and not receiver_player:
            yield event.plain_result(f"在本宇宙未寻找到（{receiver_name}）")
            return

        blocked, cd_msg = self._player_cooldown_block(
            event, "gift_send", GIFT_SEND_COOLDOWN_MSG,
            constants.INTERACTION_COOLDOWN_SECONDS,
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return
        self._player_cooldown_start(
            event, "gift_send", constants.INTERACTION_COOLDOWN_SECONDS
        )

        # 扣道具、扣手续费、写 pending 在同一事务内完成；失败整体回滚。
        try:
            outcome = await self.ladder_service.send_gift(
                group_id, sender_player.player_id, sender_name,
                receiver_player.player_id, receiver_name,
                item_raw, quantity,
            )
        except Exception:
            self._player_cooldown_clear(event, "gift_send")
            logger.exception("[Gift] 赠送事务失败，已回滚")
            yield event.plain_result("赠送失败，已回滚；请稍后再试。")
            return
        if not outcome.ok:
            self._player_cooldown_clear(event, "gift_send")
            yield event.plain_result(outcome.message)
            return

        from astrbot_plugin_faith_ladder.message_formatter import format_gift_request
        notification = format_gift_request(
            sender_name, receiver_name, outcome.item_name, outcome.grade,
            outcome.quantity, point_cost=outcome.cost,
        )
        yield event.plain_result(f"{outcome.message}\n\n{notification}")

    async def _accept_gift_impl(self, event: "AstrMessageEvent"):
        """接收方接受赠送，无需参数。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, "gift_accept")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        is_god = await self._check_perm(event)
        args = self._get_args(event, "接受道具")

        if is_god and args:
            # 诸神可指定接收方（跳过名片检测）
            at_user_id = await self._get_at_user_id(event)
            receiver_player = None
            if at_user_id:
                receiver_player, err = await self._resolve_player_by_at(group_id, at_user_id, event)
                if err:
                    yield event.plain_result(err)
                    return
            if not receiver_player:
                # 没 @ 或 @ 解析失败，从参数文本取第一个词
                cleaned = CQ_CODE_RE.sub('', args).strip()
                parts = cleaned.split()
                if parts:
                    receiver_player = await self.db_manager.get_player_by_name(group_id, parts[0])
            if not receiver_player:
                yield event.plain_result("无法识别接收方，请指定玩家名或 @ 玩家。")
                return
            receiver_id = str(receiver_player.player_id)
        else:
            # 所有人默认通过 QQ 绑定鉴权（防名片冒充）
            receiver_player = await self._resolve_self_player(event)
            if not receiver_player:
                name = await self._resolve_player_name(event)
                if name:
                    yield event.plain_result(
                        f"玩家 {name} 尚未绑定 QQ，无法接受道具。\n"
                        "请让诸神使用「绑定QQ @你」完成绑定。"
                    )
                else:
                    yield event.plain_result(
                        "你尚未绑定 QQ，无法接受道具。\n"
                        "请让诸神使用「绑定QQ @你」完成绑定。"
                    )
                return
            receiver_id = str(receiver_player.player_id)

        yield event.plain_result(await self._settle_gift(group_id, receiver_id, 'accept', is_god))

    async def _reject_gift_impl(self, event: "AstrMessageEvent"):
        """接收方拒绝赠送，无需参数。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, "gift_reject")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        is_god = await self._check_perm(event)
        args = self._get_args(event, "拒绝道具")

        if is_god and args:
            # 诸神可指定接收方（跳过 QQ 绑定检测）
            at_user_id = await self._get_at_user_id(event)
            receiver_player = None
            if at_user_id:
                receiver_player, err = await self._resolve_player_by_at(group_id, at_user_id, event)
                if err:
                    yield event.plain_result(err)
                    return
            if not receiver_player:
                cleaned = CQ_CODE_RE.sub('', args).strip()
                parts = cleaned.split()
                if parts:
                    receiver_player = await self.db_manager.get_player_by_name(group_id, parts[0])
            if not receiver_player:
                yield event.plain_result("无法识别接收方，请指定玩家名或 @ 玩家。")
                return
            receiver_id = str(receiver_player.player_id)
        else:
            # 所有人默认通过 QQ 绑定鉴权（防名片冒充）
            receiver_player = await self._resolve_self_player(event)
            if not receiver_player:
                name = await self._resolve_player_name(event)
                if name:
                    yield event.plain_result(
                        f"玩家 {name} 尚未绑定 QQ，无法拒绝道具。\n"
                        "请让诸神使用「绑定QQ @你」完成绑定。"
                    )
                else:
                    yield event.plain_result(
                        "你尚未绑定 QQ，无法拒绝道具。\n"
                        "请让诸神使用「绑定QQ @你」完成绑定。"
                    )
                return
            receiver_id = str(receiver_player.player_id)

        yield event.plain_result(await self._settle_gift(group_id, receiver_id, 'reject', is_god))

    async def _settle_gift(self, group_id, receiver_id, action, is_god):
        try:
            gift = await self.db_manager.get_pending_gift(group_id, receiver_id)
            if not gift:
                verb = '接受' if action == 'accept' else '拒绝'
                return f'没有待{verb}的赠送。'
            _, message = await self.ladder_service.gifts.settle(
                group_id, receiver_id, gift['gift_id'], action,
                is_god=is_god, daily_limit=self._cfg('gift_daily_accept_limit'),
            )
            return message
        except Exception:
            logger.exception('[Gift] 赠送结算失败')
            return '赠送结算失败，请稍后重试。'
