"""
查询类指令的实现体：`查询` 与 `查询储物空间`。

装饰器注册在 main.py 上，本模块只提供实现体（见 commands/__init__.py 的约定）。
宿主类需具备：config / db_manager / ladder_service / permission_service /
cooldown_manager，以及 main.py 中的 _get_group_id / _get_args / _check_perm /
_get_at_user_id / _resolve_player_by_at /
_resolve_target_or_self / _resolve_self_player / _send_forward_text。
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Optional

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.shared import resolve_at_target
from astrbot_plugin_faith_ladder.messages import (
    INVENTORY_COOLDOWN_MSG,
    INVENTORY_EASTER_EGG_MESSAGES,
    PLAYER_NOT_FOUND,
    QUERY_COOLDOWN_MSG,
)

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


class QueryCommandsMixin:
    """`查询` 与 `查询储物空间` 的实现体。"""

    async def _query_impl(self, event: "AstrMessageEvent"):
        """查询玩家信息。支持查自己、诸神指定玩家名、@用户、批量查询。"""
        blocked, gate_msg = await self._gate(event, "query")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)

        args = self._get_args(event, "查询")
        if not args:
            for alias in ("query", "查看"):
                args = self._get_args(event, alias)
                if args:
                    break

        # 先检测权限（超管/诸神/群主·群管理统一走 _check_perm，避免这里再抄一份判定）
        has_perm = await self._check_perm(event)
        target_name = None
        target_names = None  # 批量查询用

        if has_perm:
            # 诸神/管理员：处理 @ 或玩家名参数
            at_user_id = await self._get_at_user_id(event)
            if at_user_id:
                target, error = await self._resolve_player_by_at(group_id, at_user_id, event)
                if not target:
                    yield event.plain_result(error or "无法从该用户的名片识别到玩家。")
                    return
                target_name = target.player_name
            else:
                # 解析玩家名参数
                args_str = args.strip() if args else ""
                # 检测是否为批量查询（多个空格分隔的名字）
                name_parts = args_str.split() if args_str else []
                if len(name_parts) > 1:
                    # 批量查询模式
                    target_names = name_parts
                else:
                    # 单查询模式
                    target_name, _, error = await self._resolve_target_or_self(event, args_str)
                    if error:
                        yield event.plain_result(error)
                        return
        else:
            # 非诸神：强制 QQ 识别（高性能，需先绑定 QQ）
            self_player = await self._resolve_self_player(event)
            if not self_player:
                yield event.plain_result(
                    "无法识别你的身份，请先让诸神使用「绑定QQ @你」完成绑定。"
                )
                return
            target_name = self_player.player_name

        # 诸神/管理员与批量查询不受冷却限制；普通玩家按人计 600s
        if not has_perm:
            blocked, cd_msg = self._player_cooldown_block(
                event, "query", QUERY_COOLDOWN_MSG
            )
            if blocked:
                if cd_msg:
                    yield event.plain_result(cd_msg)
                self._stop_event_quietly(event)
                return
            self._player_cooldown_start(event, "query")

        init_ladder = constants.INIT_LADDER_SCORE
        init_pilgrimage = constants.INIT_PILGRIMAGE_SCORE

        # 批量查询模式
        if target_names:
            cards_text, not_found = await self.ladder_service.get_player_cards_by_names(
                group_id, target_names,
                init_ladder=init_ladder,
                init_pilgrimage=init_pilgrimage
            )
            if not cards_text and not_found:
                yield event.plain_result(
                    "".join(PLAYER_NOT_FOUND.format(name=n) for n in not_found)
                )
                return
            result_parts = []
            if cards_text:
                result_parts.append(cards_text)
            if not_found:
                result_parts.append(f"\n以下玩家不在本宇宙: {', '.join(not_found)}")
            yield event.plain_result("\n".join(result_parts))
            return

        # 单查询模式
        text = await self.ladder_service.get_player_card_by_name(
            group_id, target_name,
            init_ladder=init_ladder,
            init_pilgrimage=init_pilgrimage
        )
        if not text:
            yield event.plain_result(PLAYER_NOT_FOUND.format(name=target_name))
            return
        yield event.plain_result(text)

    async def _query_inventory_impl(self, event: "AstrMessageEvent"):
        """查看玩家储物空间。查自己（含彩蛋）或诸神批量查询。"""
        blocked, gate_msg = await self._gate(event, "query_inventory")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)

        has_perm = await self._check_perm(event)

        args = self._get_args(event, "查询储物空间")
        args = args.strip() if args else ""

        if has_perm:
            # 诸神/管理员：@ 目标支持（@ 时后续 args 可为空）
            has_at, at_player, at_error = await resolve_at_target(self, event, group_id)
            if at_error:
                yield event.plain_result(at_error)
                return
            if has_at:
                names = [at_player.player_name]
            else:
                # 必须指定目标
                if not args:
                    yield event.plain_result("用法：查询储物空间 <玩家名> [玩家名2 ...]")
                    return
                names = args.split()
        else:
            # 非诸神：强制 QQ 识别（高性能，需先绑定 QQ）
            self_player = await self._resolve_self_player(event)
            if not self_player:
                yield event.plain_result(
                    "无法识别你的身份，请先让诸神使用「绑定QQ @你」完成绑定。"
                )
                return
            names = [self_player.player_name]

            # 查询储物空间与「查询」共用冷却时长，但各记各的窗口（键不同）
            blocked, cd_msg = self._player_cooldown_block(
                event, "inventory", INVENTORY_COOLDOWN_MSG
            )
            if blocked:
                if cd_msg:
                    yield event.plain_result(cd_msg)
                self._stop_event_quietly(event)
                return
            self._player_cooldown_start(event, "inventory")

            # 储物空间彩蛋：非诸神查自己时独立掷骰，命中即回一条
            if self._cfg("inventory_easter_egg_enabled"):
                egg = self._inventory_easter_egg_reply()
                if egg is not None:
                    yield event.plain_result(egg)
                    return

        results = []
        not_found = []
        for name in names:
            text = await self.ladder_service.get_inventory_text(group_id, name)
            if text is None:
                not_found.append(name)
            else:
                results.append(text)

        parts = []
        if results:
            parts.append("\n\n".join(results))
        if not_found:
            parts.append(f"\n以下玩家不在本宇宙: {', '.join(not_found)}")

        text = "\n".join(parts) if parts else "未查询到任何玩家。"

        # 默认使用合并转发，失败时回退为纯文本
        if await self._send_forward_text(event, group_id, "储物空间", text):
            return
        yield event.plain_result(text)
        event.stop_event()

    def _inventory_easter_egg_reply(self) -> Optional[str]:
        """储物空间彩蛋：每次查询独立掷骰，命中返回一条内置文案，否则 None。

        3.10.1 起取消持续窗口：不再读写数据库，也不再重放同一条。
        """
        if not INVENTORY_EASTER_EGG_MESSAGES:
            return None
        if random.random() >= self._cfg("inventory_easter_egg_probability"):
            return None
        return random.choice(INVENTORY_EASTER_EGG_MESSAGES)
