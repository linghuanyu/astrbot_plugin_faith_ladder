"""
祷词触发。

实现体所在模块：`@filter.command` 装饰器与指令注册保留在 main.py。
AstrBot 只扫描插件类自身的方法来注册指令，装饰器放进 mixin 会被沿 MRO
重复扫到，导致重复注册并中断后续指令的注册（约定见 commands/__init__.py）。
"""

from __future__ import annotations

import random
from datetime import datetime
from typing import TYPE_CHECKING, Tuple

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.commands.shared import sync_group_card
from astrbot_plugin_faith_ladder.text_utils import PRAYER_NORMALIZE_RE
from astrbot_plugin_faith_ladder.message_formatter import format_prayer_trigger
from astrbot_plugin_faith_ladder.messages import CMD_NAMES, GOD_PRAISE
from astrbot_plugin_faith_ladder.models import FAITH_TO_PATH
from astrbot_plugin_faith_ladder.db_manager import BEIJING_TZ
from astrbot_plugin_faith_ladder.prayer_messages import PRAYER_TEXTS
try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)


class PrayerCommandsMixin:
    """祷词触发。"""

    async def _prayer_message_impl(self, event: "AstrMessageEvent"):
        """监听所有消息，检测祷词触发。（注册在 main.py）"""
        logger.debug(f"[PrayerTrigger] Message received: {event.message_str}")

        # 1. 快速过滤：必须是群消息（非私聊）
        if not hasattr(event.message_obj, 'group_id') or not event.message_obj.group_id:
            logger.debug("[PrayerTrigger] Not a group message")
            return

        group_id = self._get_group_id(event)
        logger.debug(f"[PrayerTrigger] Group: {group_id}")

        # 2. 快速过滤：群是否在配置列表中
        trigger_groups = self._cfg("prayer_trigger_groups")
        logger.debug(f"[PrayerTrigger] Trigger groups: {trigger_groups}")
        if group_id not in trigger_groups:
            logger.debug(f"[PrayerTrigger] Group {group_id} not in trigger list")
            return

        # 3. 获取消息纯文本
        text = event.message_str
        if not text:
            return

        # 4. 快速过滤：不是命令才处理（避免与命令冲突）
        if self._is_command_message(text):
            return

        # 5. 快速长度预过滤（含标点空格，祷词 8 字 + 最多 12 个标点 = 20）
        text_len = len(text)
        if text_len < 8 or text_len > 20:
            logger.debug(f"[PrayerTrigger] Length pre-filter: {text_len} chars, skipped")
            return

        # 6. 快速汉字计数（恰好 8 个汉字才继续）
        if self._quick_chinese_count(text) != 8:
            logger.debug("[PrayerTrigger] Chinese count != 8, skipped")
            return

        # 7. 现在才做完整归一化（仅对潜在祷词消息）
        normalized = self._normalize_prayer_text(text)
        if not normalized:
            return

        # 8. 快速匹配：是否匹配任何祷词（缓存查找，O(1)）
        matched_faith = self._prayer_cache.get(normalized)
        logger.debug(f"[PrayerTrigger] Matched faith: {matched_faith}, cache size: {len(self._prayer_cache)}")
        if not matched_faith:
            logger.debug("[PrayerTrigger] No prayer match")
            return

        # 8.5 过闸门（群访问控制/功能开关/状态阻断）。
        # 放在这里而不是函数开头：本实现体监听的是**所有**消息，闸门里的状态判定
        # 要查一次数据库，放在最前面会让每条闲聊都多打一次 DB；放在祷词命中之后，
        # 只有真正的祷词消息才会触发查询。
        blocked, gate_msg = await self._gate(event, "prayer")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return

        # 8.6 诸神（诸神列表成员）发送命中**自己信仰**的祷词：只回一句赞美。
        #
        # 位置：放在闸门之后（群访问控制/功能开关/状态阻断对诸神同样生效），
        # 放在身份解析之前。
        # 口径：严格只认诸神列表（超管与群角色都不算），且只认自己的信仰——
        # 无信仰不触发，祈祷别的信仰也不触发。不计分、不写今日记录、不限次数
        # （与玩家「每天一次」无关；玩家流程一个字都没动）。
        # 白名单成员无论是否绑定玩家，都只按诸神路径处理：命中自己信仰才赞美，
        # 其余静默返回，绝不落到下面的玩家祷词路径（否则绑定玩家后念其他信仰
        # 的祷词会被按玩家结算）。
        sender_id = str(event.get_sender_id())
        if await self.db_manager.is_whitelisted(sender_id):
            god_faith = await self._get_god_faith(sender_id)
            if god_faith and god_faith == matched_faith:
                yield event.plain_result(GOD_PRAISE.format(faith=god_faith))
                event.stop_event()
            return

        # 9. 现在才解析玩家身份（昂贵操作，仅对潜在祷词消息执行）
        player = await self._resolve_self_player(event)
        logger.debug(f"[PrayerTrigger] Player resolved: {player.player_name if player else None}, specific_faith: {player.specific_faith if player else None}")
        if not player:
            logger.debug("[PrayerTrigger] Player not found")
            return

        # 10. 只在字段缺失时才获取名片补全
        card = ""
        if not player.specific_faith or not player.class_:
            try:
                member_info = await event.bot.get_group_member_info(group_id=int(group_id), user_id=int(sender_id))
                card = member_info.get("card", "") or member_info.get("nickname", "")
            except Exception as e:
                logger.debug(f"[PrayerTrigger] Failed to get member info: {e}")

        profile = self._parse_card_info(card) if card else {}
        result = await self._settle_prayer(group_id, sender_id, matched_faith, profile)
        if not result:
            return
        player, display_delta, is_crit, streak = result
        self.ladder_service.invalidate_leaderboard_cache(group_id)

        # 分数已提交：_settle_prayer 返回的 player 是更新前的旧快照，必须按 QQ
        # 重新读取最新记录再同步群名片；没开计分或本次变化为 0 时不必多打一次接口。
        if self._cfg("prayer_score_enabled") and display_delta != 0:
            latest = await self.db_manager.get_player_by_qq(group_id, sender_id)
            if latest is not None:
                await sync_group_card(self, event, group_id, latest)

        # 15. 回复群消息 + 阻止 AI 也响应祷词（显示随机结果）
        msg = format_prayer_trigger(
            player.player_name, player.specific_faith, matched_faith, display_delta, self.config,
            crit=is_crit, streak=streak,
        )
        yield event.plain_result(msg)
        event.stop_event()

    async def _settle_prayer(self, group_id, sender_id, matched_faith, profile):
        db = self.db_manager
        async with db.transaction():
            player = await db.get_player_by_qq(group_id, sender_id)
            today = datetime.now(BEIJING_TZ).date()
            day = today.isoformat()
            if not player or await db.has_prayer_hit_today(group_id, player.player_id, day=day):
                return None
            specific = player.specific_faith or profile.get('specific_faith')
            path = FAITH_TO_PATH.get(specific)
            if not path or (player.faith and player.faith != path):
                return None
            if not player.specific_faith or not player.faith:
                player = await db.set_player_specific_faith(group_id, player.player_id, specific, commit=False)
            if (not player.class_ and profile.get('class_') and
                    profile.get('faith') in (None, path) and
                    profile.get('specific_faith') in (None, specific)):
                player = await db.set_player_class(group_id, player.player_id, profile['class_'], path, commit=False)
            matches = specific == matched_faith
            low, high = self._resolve_prayer_delta_range(matches)
            display = random.randint(low, high)
            delta = display if self._cfg('prayer_score_enabled') else 0
            if not await db.record_prayer_hit(group_id, player.player_id, delta, day=day):
                raise RuntimeError('祷词记录写入失败')
            if delta and not await db.update_scores(group_id, player.player_id, 0, delta,
                                                    'prayer_trigger', '祷词触发', commit=False):
                raise RuntimeError('祷词积分写入失败')
            streak = await db.get_prayer_streak(group_id, player.player_id, today=today)
            return player, display, matches and high > low and display == high, streak

    def _build_prayer_cache(self):
        """构建祷词缓存：{归一化祷词: 具体信仰名} 与指令前缀集合。

        3.10.1 起祷词原文与指令名都是代码常量，初始化时构建一次即可；
        不再随 WebUI 配置变化重建。
        """
        self._prayer_cache = {}
        for faith, prayers in PRAYER_TEXTS.items():
            if not prayers:
                logger.warning(f"[PrayerTrigger] {faith} 的祷词为空，该信仰无法触发")
            for prayer in prayers:
                normalized = self._normalize_prayer_text(prayer)
                if not normalized:
                    continue
                previous = self._prayer_cache.get(normalized)
                if previous and previous != faith:
                    # 归一化后撞车时后写者覆盖前者，只在这里告警一次。
                    logger.warning(
                        f"[PrayerTrigger] 祷词「{normalized}」同时配给了 {previous} 与 {faith}，"
                        f"{faith} 生效，{previous} 将无法触发"
                    )
                self._prayer_cache[normalized] = faith

        self._command_prefixes = {name for name in CMD_NAMES.values() if name}

    def _normalize_prayer_text(self, text: str) -> str:
        """去除所有标点和空格，仅保留中文字符和字母数字。"""
        return PRAYER_NORMALIZE_RE.sub('', text).strip()

    def _resolve_prayer_delta_range(self, faith_matches: bool) -> Tuple[int, int]:
        """祷词的分值区间（闭区间）：命中自己信仰与渎神各一对，固定为代码常量。"""
        if faith_matches:
            lo, hi = constants.PRAYER_SCORE_MIN, constants.PRAYER_SCORE_MAX
        else:
            lo, hi = constants.PRAYER_BLASPHEMY_SCORE_MIN, constants.PRAYER_BLASPHEMY_SCORE_MAX
        return (hi, lo) if lo > hi else (lo, hi)

    def _is_command_message(self, text: str) -> bool:
        """检查消息是否以已注册的命令前缀开头。"""
        text_stripped = text.strip()
        return any(text_stripped.startswith(prefix) for prefix in self._command_prefixes if prefix)

    def _quick_chinese_count(self, text: str) -> int:
        """快速统计汉字数量（不做完整归一化）。"""
        return sum(1 for c in text if '一' <= c <= '鿿')
