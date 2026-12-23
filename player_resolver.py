"""只读的 QQ、名片和指令目标解析。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Tuple

from astrbot_plugin_faith_ladder import card_utils
from astrbot_plugin_faith_ladder.models import Player

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

try:
    from astrbot.api import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)


class PlayerResolver:
    def __init__(self, plugin):
        self.plugin = plugin

    @property
    def db_manager(self):
        return self.plugin.db_manager

    async def _resolve_self_player(self, event: AstrMessageEvent) -> Optional[Player]:
        """通过发送者的 QQ 号查找绑定的玩家记录（强鉴权，不可伪造）。"""
        group_id = self.plugin._get_group_id(event)
        qq_id = str(event.get_sender_id())
        return await self.db_manager.get_player_by_qq(group_id, qq_id)

    async def _resolve_self_player_lenient(self, event: AstrMessageEvent) -> Optional[Player]:
        """仅供只读提示，不能作为授权依据。"""
        player = await self._resolve_self_player(event)
        if player:
            return player
        name = await self._resolve_player_name(event)
        if not name:
            return None
        group_id = self.plugin._get_group_id(event)
        return await self.db_manager.get_player_by_name(group_id, name)

    async def _resolve_player_by_at(
        self, group_id: str, at_user_id: Optional[str], event: AstrMessageEvent
    ) -> Tuple[Optional[Player], Optional[str]]:
        """@ 用户优先使用已绑定的 QQ，名片只能匹配未绑定玩家。
        返回 (player, error_message)。成功时 error_message=None；
        失败或歧义时 player=None 且 error_message 已给出。
        """
        if not at_user_id:
            return None, None
        bound = await self.db_manager.get_player_by_qq(group_id, str(at_user_id))
        if bound:
            return bound, None
        try:
            try:
                # no_cache=True：协议端默认缓存群名片，刚改完名片就 @ 会读到旧版
                # （与 _fetch_member_card 同样的线上问题），这里必须绕开缓存。
                info = await event.bot.get_group_member_info(
                    group_id=int(group_id), user_id=int(at_user_id), no_cache=True
                )
            except TypeError:
                # 老协议端/包装不认 no_cache：退回普通调用（保持旧行为）
                info = await event.bot.get_group_member_info(
                    group_id=int(group_id), user_id=int(at_user_id)
                )
            card = info.get("card") or info.get("nickname") or ""
        except Exception as e:
            # 取不到群名片（机器人不在群、无权限、协议端异常）时 @ 仍可能靠 QQ 绑定
            # 命中；但走到这里说明还没命中绑定，留痕便于排查"@ 了人却无法识别"。
            logger.warning(
                f"[ResolvePlayer] 读取群名片失败，无法按名片匹配 @ 用户 "
                f"group={group_id} qq={at_user_id}: {e}"
            )
            return None, None
        if not card:
            return None, None
        words = self._extract_card_words(card)
        matched = []
        for w in dict.fromkeys(words):
            p = await self.db_manager.get_player_by_name(group_id, w)
            if p:
                matched.append(p)
        if len(matched) == 1:
            if matched[0].qq_id:
                return None, "名片匹配的玩家已绑定其他 QQ，请核实后直接指定玩家名。"
            return matched[0], None
        if len(matched) > 1:
            names = "、".join(p.player_name for p in matched)
            return None, f"名片匹配到多个玩家（{names}），请直接指定玩家名。"
        return None, None

    async def _resolve_name_from_card(self, card: str, group_id: str) -> Optional[str]:
        """从群名片解析玩家名，通过数据库匹配确认。
        尝试名片中的每个词，返回第一个匹配数据库玩家名的词。
        无匹配则返回 None。
        """
        words = self._extract_card_words(card)

        # 逐个匹配数据库
        for word in words:
            player = await self.db_manager.get_player_by_name(group_id, word)
            if player:
                return word

        return None

    async def _resolve_player_name(self, event: AstrMessageEvent) -> Optional[str]:
        """只读识别群名片。"""
        try:
            sender_id = str(event.get_sender_id())
            group_id = self.plugin._get_group_id(event)
            info = await event.bot.get_group_member_info(
                group_id=int(group_id), user_id=int(sender_id)
            )
            card = info.get("card", "") or info.get("nickname", "")
            if card:
                return await self._resolve_name_from_card(card, group_id)
        except Exception as e:
            # 取群名片失败（机器人不在群、无权限、协议端异常）会让"自动识别自己"
            # 直接失效，用户只看到一句"请指定玩家名"。此前这里是 pass，
            # 排查时完全看不出是没读到名片还是名片里确实没有匹配的名字。
            logger.warning(f"[ResolvePlayer] 读取群名片失败，自动识别不可用: {e}")
        return None

    async def _parse_target_name(self, event: AstrMessageEvent, args: str) -> Tuple[str, str]:
        """从命令参数中解析目标玩家名和剩余参数（诸神用）。
        返回 (target_name, rest_args)。
        """
        parts = args.strip().split(None, 1)
        rest = parts[1] if len(parts) > 1 else ""

        if not parts:
            return "", ""

        first = parts[0]
        # 检查是否是有效玩家名
        player = await self.db_manager.get_player_by_name(self.plugin._get_group_id(event), first)
        if player:
            return first, rest

        return "", args.strip()

    async def _resolve_target_or_self(
        self, event: AstrMessageEvent, args: str
    ) -> Tuple[Optional[str], str, Optional[str]]:
        """解析诸神/管理员指定的目标玩家名，返回 (player_name, rest_args, error)。

        这里**只处理诸神路径**：唯一调用点（非诸神查询）位于调用方的权限分支内，
        原"非诸神查自己"的 else 分支永远不可达（方法名里的 or_self 是历史遗留）。
        该分支已删除，同时省掉一次重复的权限查询。
        """
        target, rest = await self._parse_target_name(event, args)
        if not target:
            return None, "", "请指定玩家名。"
        return target, rest, None

    async def _find_member_by_name(
        self, event: AstrMessageEvent, player_name: str
    ) -> Optional[dict]:
        """查找群名片中包含指定玩家名的群成员。
        使用词级匹配：解析名片后逐词精确比较，避免子串误匹配。
        如果匹配到多个成员，返回 None。
        """
        try:
            members = await event.bot.get_group_member_list(
                group_id=int(self.plugin._get_group_id(event))
            )
            matches = []
            for member in members:
                card = member.get("card", "") or member.get("nickname", "")
                # 用词级匹配：解析名片后逐词比较
                words = self._extract_card_words(card)
                if player_name in words:
                    matches.append(member)
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                logger.warning(
                    f"[FindMember] 玩家名 {player_name} 匹配到 {len(matches)} 个成员，无法确定"
                )
        except Exception as e:
            # 群成员列表取不到（无权限 / 协议端不支持）时，@ 录入会退化成按名字录入；
            # 没有这行日志的话，"@ 了人却提示玩家不存在"会被当成名字写错。
            logger.warning(f"[FindMember] 取群成员列表失败，无法按名片定位 @ 的成员: {e}")
        return None

    def _extract_card_words(self, card: str) -> list:
        """从群名片中提取所有非纯数字的词（用于匹配）。实现见 card_utils。"""
        return card_utils.extract_card_words(card)

    def _extract_specific_faith(self, card: str) -> Optional[str]:
        """从【】标签中提取具体信仰名；非有效信仰返回 None。实现见 card_utils。"""
        return card_utils.extract_specific_faith(card)

    def _parse_card_info(self, card: str) -> dict:
        """解析群名片，提取具体信仰/命途/职业/玩家名。实现见 card_utils。"""
        return card_utils.parse_card_info(
            card, self.plugin._sorted_specific_classes, self.plugin._specific_class_prefixes
        )
