"""
积分录入（单条 / 批量）。

实现体所在模块：`@filter.command` 装饰器与指令注册保留在 main.py。
AstrBot 只扫描插件类自身的方法来注册指令，装饰器放进 mixin 会被沿 MRO
重复扫到，导致重复注册并中断后续指令的注册（约定见 commands/__init__.py）。
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.cooldown import cooldown_check
from astrbot_plugin_faith_ladder.commands.shared import (
    resolve_at_target, sync_group_card, sync_group_cards,
)
from astrbot_plugin_faith_ladder.messages import (
    BATCH_ALL_SUCCESS,
    BATCH_COOLDOWN_MSG,
    BATCH_PARTIAL_SKIP,
    PERMISSION_DENIED,
    PLAYER_NOT_FOUND,
)
from astrbot_plugin_faith_ladder.text_utils import to_halfwidth

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)

BATCH_CMD_NAME = "批量录入"


class ScoreCommandsMixin:
    """积分录入（单条 / 批量）。"""

    async def _add_score_impl(self, event: "AstrMessageEvent"):
        """录入积分变化。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())

        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        args = self._get_args(event, "录入积分")
        if not args:
            args = self._get_args(event, "addscore") or self._get_args(event, "加分")

        # @ 目标支持：_get_args 已剥掉 @ 文本，@ 后只剩两个分数 token
        has_at, at_player, at_error = await resolve_at_target(self, event, group_id)
        if at_error:
            yield event.plain_result(at_error)
            return

        parts = args.split()
        if has_at:
            if len(parts) != 2:
                yield event.plain_result(
                    f"用法：录入积分 @玩家 <天梯分变化> <觐见梯变化>\n"
                    f"示例：录入积分 @张三 100 50"
                )
                return
            target_name = at_player.player_name
            ladder_str, pilgrimage_str = parts
        else:
            if len(parts) != 3:
                yield event.plain_result(
                    f"用法：录入积分 <玩家名> <天梯分变化> <觐见梯变化>\n"
                    f"示例：录入积分 张三 100 50"
                )
                return
            target_name, ladder_str, pilgrimage_str = parts

        max_name_len = constants.PLAYER_NAME_MAX_LENGTH
        if len(target_name) > max_name_len:
            yield event.plain_result(f"玩家名过长，最长 {max_name_len} 个字符。")
            return

        try:
            # 折半角是为了全角正负号（＋16 / －5）：int() 自己就吃全角数字（int('１２３')==123），
            # 但认不出全角的加减号，会直接 ValueError。
            ladder_delta = int(to_halfwidth(ladder_str))
            pilgrimage_delta = int(to_halfwidth(pilgrimage_str))
        except ValueError:
            yield event.plain_result("分数必须是整数。示例：100 50 或 -20 10")
            return

        # 3.10.1 起固定允许负分
        if has_at:
            target_player = at_player
        else:
            target_player = await self.db_manager.get_player_by_name(group_id, target_name)
        if not target_player:
            yield event.plain_result(PLAYER_NOT_FOUND.format(name=target_name))
            return
        target_id = target_player.player_id

        success, message = await self.ladder_service.add_score(
            group_id, target_id, target_name, ladder_delta, pilgrimage_delta, user_id
        )
        if success:
            # 分数已提交：按最新记录同步群名片（失败只记日志，不影响回复）
            latest = await self.db_manager.get_player(group_id, target_id)
            if latest is None:
                latest = await self.db_manager.get_player_by_name(group_id, target_name)
            await sync_group_card(self, event, group_id, latest)
        yield event.plain_result( message)

    # === 紧凑格式批量录入：同用户串行锁（仅内存态） ===

    def _batch_lock_map(self):
        locks = getattr(self, "_batch_locks", None)
        if not isinstance(locks, dict):
            locks = {}
            self._batch_locks = locks
        return locks

    def _batch_user_lock(self, key):
        """同一 (群, 用户) 的批量录入串行化锁；按需创建，不同用户互不阻塞。"""
        locks = self._batch_lock_map()
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    @staticmethod
    def _event_message_id(event):
        return getattr(getattr(event, "message_obj", None), "message_id", None)

    async def _settle_batch(self, event, group_id, user_id, cd_key, parsed_list):
        """真正的批量结算并返回回复文本（标准直录路径）。"""
        # 参数与文本都有效，此时才占用冷却
        self.cooldown_manager.set_cooldown(cd_key)

        changed_players = []
        success_count, success_details, skipped = await self.ladder_service.batch_add_scores(
            group_id, parsed_list, user_id, changed_players=changed_players
        )
        # 批量事务已提交：只对积分确有变化的玩家同步群名片（去重、限并发，失败只记日志）
        if changed_players:
            await sync_group_cards(self, event, group_id, changed_players)

        if success_count == 0 and not skipped:
            # 零成功且零跳过：只可能是事务失败回滚（玩家全不存在时 skipped 会带回名字）
            return (
                "批量录入未能写入任何数据（数据库错误，已回滚）。\n"
                "请稍后重试；若反复失败请查看日志。"
            )

        if skipped:
            reply_parts = [BATCH_PARTIAL_SKIP.format(
                success=success_count, skip=len(skipped)
            )]
        else:
            reply_parts = [BATCH_ALL_SUCCESS.format(count=success_count)]
        if success_details:
            reply_parts.append("\n".join(success_details))
        if skipped:
            reply_parts.append(f"\n以下玩家不在本宇宙，已跳过: {', '.join(skipped)}")

        # 自动将批量录入消息设置为精华消息（仅在确有写入时才标记）
        await self._try_set_essence(event)
        return "\n".join(reply_parts)

    async def _batch_add_score_locked(self, event, group_id, user_id, key):
        """批量录入的权限与参数处理体（闸门已在 _batch_add_score_impl 调用）。"""
        if not await self._check_perm(event):
            return PERMISSION_DENIED["god_only"]

        # Extract text after command name
        args = self._get_args(event, BATCH_CMD_NAME)
        if not args:
            args = self._get_args(event, "batch") or self._get_args(event, "bl")
        args = args.strip()

        cooldown_seconds = constants.LADDER_COOLDOWN_SECONDS
        cd_key = f"{user_id}:batch"

        # Cooldown check（先查冷却，但等参数校验通过后才真正占用 —
        # 否则一条写错的指令会白白烧掉 600 秒冷却，改对了也发不出去）
        blocked, cd_msg = cooldown_check(
            self.cooldown_manager, cd_key, cooldown_seconds, BATCH_COOLDOWN_MSG
        )
        if blocked:
            if cd_msg:
                return cd_msg
            self._stop_event_quietly(event)
            return None

        if not args:
            return (
                "用法：批量录入 后粘贴结算文本\n"
                "标准格式示例：批量录入 【玩家：XXX】【获得道具：铁剑】"
                "【登神之路+16】【觐见之梯+2】【信仰点+100】\n"
                "紧凑格式（每行一人；转换结果可复制后再批量录入）：\n"
                "批量录入 张三 铁剑 16 2 信仰点100\n"
                "李四  14 2 信仰点-20"
            )

        if re.search(r'玩家[：:]', args):
            # 标准格式：保持原一步直录
            parsed_list, parse_err = self.ladder_service.parse_batch_scores(args)
            if parse_err:
                return f"解析失败：{parse_err}"
            return await self._settle_batch(
                event, group_id, user_id, cd_key, parsed_list
            )

        # 紧凑格式：只转换（读当前分）+ 输出多行标签块；不写库、不占冷却、不设精华
        converted, conv_err = await self.ladder_service.convert_compact_batch_text(
            group_id, args
        )
        if conv_err:
            return f"解析失败：{conv_err}"
        if not converted:
            return "解析失败：未从文本中解析到有效数据，请检查格式是否正确。"
        parsed_list, parse_err = self.ladder_service.parse_batch_scores(converted)
        if parse_err:
            return f"解析失败：{parse_err}"
        return converted

    async def _batch_add_score_impl(self, event: "AstrMessageEvent"):
        """批量录入积分。（注册在 main.py）

        含「玩家：」的标准结算文本直接写库（原逻辑）；
        逐行紧凑格式只转换为多行标签块返回，不写库、不占冷却、不设精华；
        用户复制转换文本后再发「批量录入」才按标准格式写入。
        """
        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())
        key = (group_id, user_id)
        async with self._batch_user_lock(key):
            # 闸门必须在锁内、所有回复/数据库操作之前（静态守卫会检查本方法含 _gate）
            blocked, gate_msg = await self._gate(event, None)
            if blocked:
                reply = gate_msg
            else:
                reply = await self._batch_add_score_locked(event, group_id, user_id, key)
        if reply is not None:
            yield event.plain_result(reply)

    async def _try_set_essence(self, event: AstrMessageEvent):
        """尝试将批量录入消息设置为精华消息。失败时静默忽略。"""
        try:
            message_id = self._event_message_id(event)
            # 获取消息 ID（AstrBot 统一消息对象）
            if not message_id:
                return
            await event.bot.set_essence_msg(message_id=int(message_id))
        except Exception as e:
            logger.debug(f"[Essence] 设置精华消息失败（可能无权限或不支持）: {e}")
