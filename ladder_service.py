"""
Ladder service - core business logic for score management.
"""

import aiosqlite
import re
import time
from typing import Optional, List, Dict, Any, Tuple, Callable, Awaitable
from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.models import Player, VALID_CLASSES, VALID_PATHS, FAITH_TO_PATH
from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.player_ids import is_canonical_qq
from astrbot_plugin_faith_ladder.faith_messages import OATH_TEXTS
from astrbot_plugin_faith_ladder.message_formatter import (
    format_leaderboard,
    format_pilgrimage_leaderboard,
    format_player_card,
    format_score_result,
    format_inventory,
    format_faith_line,
)
from astrbot_plugin_faith_ladder.messages import PLAYER_NOT_FOUND
from astrbot_plugin_faith_ladder.gift_service import GiftService, GiftSendOutcome
from astrbot_plugin_faith_ladder.plugin_config import cfg_get
from astrbot_plugin_faith_ladder.terms import patron_abandoned_oath
from astrbot_plugin_faith_ladder.item_utils import (
    parse_item_full_name,
    format_item_display,
    extract_item_quantity,
)
from astrbot_plugin_faith_ladder.text_utils import render_template, to_halfwidth

try:
    from astrbot.api import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)

# 单个道具一次批量录入的数量上限。解析时按数量展开成列表，不设上限的话
# 一条 `铁剑*2000000` 就能让插件吃掉几十 MB 内存。
MAX_ITEM_QUANTITY = 9999


class LadderService:
    """Core business logic for the faith ladder plugin."""

    # 排行榜缓存兜底 TTL（秒）；3.10.1 起固定为 120，0 表示不缓存。
    # 保留 ttl_getter 注入点只为测试能构造 0/超长 TTL 的缓存场景。
    LEADERBOARD_CACHE_TTL = constants.LEADERBOARD_CACHE_TTL

    def __init__(
        self,
        db_manager: DatabaseManager,
        ttl_getter: Optional[Callable[[], int]] = None,
        config_getter: Optional[Callable[[], dict]] = None,
    ):
        """装配业务逻辑层：持有 DB 管理器与排行榜缓存。

        ttl_getter：测试用缓存 TTL 注入点；不注入时用固定 120 秒。
        config_getter：返回当前配置；目前只用于 `inventory_capacity`（仍可在 WebUI 配）。
        """
        self.db = db_manager
        self.gifts = GiftService(self)
        self._ttl_getter = ttl_getter
        self._config_getter = config_getter
        # 排行榜缓存：{(group_id, limit, min_score): (players, timestamp)}
        self._leaderboard_cache = {}
        self._pilgrimage_cache = {}

    def _config(self) -> dict:
        """当前配置快照；未注入或读取异常时返回空字典（各处都有内置兜底）。"""
        if self._config_getter is None:
            return {}
        try:
            return dict(self._config_getter() or {})
        except Exception:
            return {}

    def _cache_ttl(self) -> int:
        """当前榜单缓存秒数（0 = 不缓存）。配置异常时回落类默认值。"""
        if self._ttl_getter is None:
            return self.LEADERBOARD_CACHE_TTL
        try:
            return max(0, int(self._ttl_getter()))
        except (TypeError, ValueError):
            return self.LEADERBOARD_CACHE_TTL

    def invalidate_leaderboard_cache(self, group_id: str = None):
        """失效排行榜缓存。不传 group_id 则清空全部缓存。"""
        if group_id:
            keys_to_remove = [k for k in self._leaderboard_cache if k[0] == group_id]
            for k in keys_to_remove:
                del self._leaderboard_cache[k]
            keys_to_remove = [k for k in self._pilgrimage_cache if k[0] == group_id]
            for k in keys_to_remove:
                del self._pilgrimage_cache[k]
        else:
            self._leaderboard_cache.clear()
            self._pilgrimage_cache.clear()

    async def get_leaderboard_text(self, group_id: str, limit: int = 10, min_ladder_score: int = 0) -> str:
        """Get formatted ladder leaderboard text.

        min_ladder_score 为榜单门槛：低于该分不上榜。榜空且门槛 > 0 时说明原因，
        否则玩家会以为是数据丢了。
        """
        players = await self.get_top_players(group_id, limit, min_ladder_score)
        if not players and min_ladder_score > 0:
            return f"暂无排名数据（登神之路低于 {min_ladder_score} 分不上榜）。"
        return format_leaderboard(players, limit)

    async def get_top_players(self, group_id: str, limit: int = 10, min_ladder_score: int = 0) -> List[Player]:
        """获取登神之路排行榜，带 30 秒缓存。

        缓存键必须带上门槛：门槛来自配置，WebUI 改完后若只按 (群, 人数) 命中旧缓存，
        会继续按旧门槛显示最多 30 秒。
        """
        ttl = self._cache_ttl()
        cache_key = (group_id, limit, min_ladder_score)
        now = time.time()
        if ttl > 0 and cache_key in self._leaderboard_cache:
            players, timestamp = self._leaderboard_cache[cache_key]
            if now - timestamp < ttl:
                return players
        players = await self.db.get_top_players(group_id, limit, min_ladder_score)
        if ttl > 0:
            self._leaderboard_cache[cache_key] = (players, now)
        return players

    async def get_pilgrimage_leaderboard_text(self, group_id: str, limit: int = 10) -> str:
        """Get formatted pilgrimage leaderboard text."""
        players = await self.get_top_players_by_pilgrimage(group_id, limit)
        return format_pilgrimage_leaderboard(players, limit)

    async def get_top_players_by_pilgrimage(self, group_id: str, limit: int = 10) -> List[Player]:
        """获取觐见之梯排行榜，带 30 秒缓存。"""
        ttl = self._cache_ttl()
        cache_key = (group_id, limit)
        now = time.time()
        if ttl > 0 and cache_key in self._pilgrimage_cache:
            players, timestamp = self._pilgrimage_cache[cache_key]
            if now - timestamp < ttl:
                return players
        players = await self.db.get_top_players_by_pilgrimage(group_id, limit)
        if ttl > 0:
            self._pilgrimage_cache[cache_key] = (players, now)
        return players

    async def get_player_card_by_name(
        self, group_id: str, player_name: str,
        init_ladder: int = 1000, init_pilgrimage: int = 100
    ) -> Optional[str]:
        """Get formatted player card by name. Returns None if not found."""
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return None
        # 同分时按另一榜分数排序
        ladder_rank = await self.db.get_player_ladder_rank(
            group_id, player.ladder_score, player.pilgrimage_score
        )
        pilgrimage_rank = await self.db.get_player_pilgrimage_rank(
            group_id, player.pilgrimage_score, player.ladder_score
        )
        # 获取有效状态
        statuses = await self.db.get_player_statuses(group_id, player.player_id)
        return format_player_card(
            player, ladder_rank, pilgrimage_rank, init_ladder, init_pilgrimage, statuses,
        )


    @staticmethod
    def _ranks_by(sorted_players: List[Player], key) -> Dict[str, int]:
        """按「严格领先的人数 + 1」计算名次：成绩完全相同者并列同一名次。

        与 DB 侧 get_player_ladder_rank / get_player_pilgrimage_rank 的
        COUNT(*) 口径保持一致。批量查询此前用 enumerate 直接给序号，
        并列时会排出不同名次，导致同一个玩家在单查与批量查里名次不同。
        sorted_players 必须已按同一 key 降序排好。
        """
        ranks: Dict[str, int] = {}
        prev_key = None
        prev_rank = 0
        for i, player in enumerate(sorted_players):
            cur_key = key(player)
            if prev_key is not None and cur_key == prev_key:
                ranks[player.player_id] = prev_rank
            else:
                prev_rank = i + 1
                ranks[player.player_id] = prev_rank
            prev_key = cur_key
        return ranks

    async def get_player_cards_by_names(
        self, group_id: str, player_names: List[str],
        init_ladder: int = 1000, init_pilgrimage: int = 100
    ) -> tuple:
        """批量查询玩家信息。返回 (cards_text, not_found_names)。
        优化：一次性获取全组玩家计算排名 + 批量查状态，将 3N+1 次 DB 降为 3 次。
        """
        if not player_names:
            return "", []

        # 1. 批量查询玩家（1 次 SQL）
        # 先按顺序去重：重复的名字会产出重复的卡片与重复的"不存在"提示
        seen = set()
        unique_names = [n for n in player_names if not (n in seen or seen.add(n))]
        players_dict = await self.db.get_players_by_names(group_id, unique_names)
        not_found = [name for name in unique_names if name not in players_dict]

        if not players_dict:
            return "", not_found

        # 按原始顺序获取玩家列表
        players = [players_dict[name] for name in unique_names if name in players_dict]

        # 2. 一次性获取全组玩家，客户端派生排名（1 次 SQL）
        all_players = await self.db.get_all_players_in_group(group_id)
        ladder_sorted = sorted(all_players, key=lambda p: (p.ladder_score, p.pilgrimage_score), reverse=True)
        pilgrimage_sorted = sorted(all_players, key=lambda p: (p.pilgrimage_score, p.ladder_score), reverse=True)
        ladder_ranks = self._ranks_by(ladder_sorted, lambda p: (p.ladder_score, p.pilgrimage_score))
        pilgrimage_ranks = self._ranks_by(pilgrimage_sorted, lambda p: (p.pilgrimage_score, p.ladder_score))

        # 3. 批量查状态（1 次 SQL）
        player_ids = [p.player_id for p in players]
        all_statuses = await self.db.get_statuses_for_players(group_id, player_ids)
        status_map = {pid: stats for pid, stats in all_statuses}

        # 组装卡片
        cards = []
        for player in players:
            ladder_rank = ladder_ranks.get(player.player_id, 0)
            pilgrimage_rank = pilgrimage_ranks.get(player.player_id, 0)
            statuses = status_map.get(player.player_id, [])
            card = format_player_card(
                player, ladder_rank, pilgrimage_rank, init_ladder, init_pilgrimage, statuses,
            )
            cards.append(card)

        # 合并所有玩家信息
        combined = "\n\n".join(cards)
        return combined, not_found


    async def add_score(
        self,
        group_id: str,
        target_player_id: str,
        target_player_name: str,
        ladder_delta: int,
        pilgrimage_delta: int,
        operator_id: str,
        reason: str = "手动录入"
    ) -> tuple[bool, str]:
        """
        Add scores to a player. Player must already exist.
        Returns (success, message).
        """
        async with self.db.transaction():
            existing = await self.db.get_player(group_id, target_player_id)
            if not existing or existing.player_name != target_player_name:
                return False, PLAYER_NOT_FOUND.format(name=target_player_name)
            updated = await self.db.update_scores(
                group_id, target_player_id, ladder_delta, pilgrimage_delta,
                operator_id, reason, commit=False,
            )
            if not updated:
                raise RuntimeError('积分写入失败')

        # 失效排行榜缓存（积分变化后排行榜可能变化）
        self.invalidate_leaderboard_cache(group_id)

        return True, format_score_result(
            target_player_name,
            ladder_delta, pilgrimage_delta,
            updated.ladder_score, updated.pilgrimage_score,
        )

    async def set_class(
        self,
        group_id: str,
        player_id: str,
        player_name: str,
        class_name: str,
    ) -> tuple[bool, str]:
        """
        Set a player's class only (faith is managed by 立誓 command).
        Returns (success, message).
        """
        # Validate class
        if not Player.validate_class(class_name):
            return False, f"无效职业: {class_name}。可选: {'/'.join(VALID_CLASSES)}"

        # Check player exists (do NOT auto-create)
        existing = await self.db.get_player(group_id, player_id)
        if not existing:
            return False, PLAYER_NOT_FOUND.format(name=player_name)

        # Set class only（不把读到的旧 faith 一起写回，避免覆盖并发立誓）
        updated = await self.db.set_player_class(group_id, player_id, class_name, None)
        if not updated:
            return False, "设置失败，请重试。"

        # 榜单会显示职业，改了必须失效缓存
        self.invalidate_leaderboard_cache(group_id)
        return True, f"职业设置成功! 职业: {class_name}"

    async def set_faith(
        self,
        group_id: str,
        player_name: str,
        faith_name: str,
    ) -> tuple[bool, str]:
        """
        Set a player's faith. Does not clear oathbreaker status.
        Returns (success, message).
        """
        # Validate faith
        if not Player.validate_faith(faith_name):
            return False, f"无效命途: {faith_name}。可选: {'/'.join(VALID_PATHS)}"

        # Check player exists
        try:
            async with self.db.transaction():
                player = await self.db.get_player_by_name(group_id, player_name)
                if not player:
                    return False, PLAYER_NOT_FOUND.format(name=player_name)

                updated = await self.db.set_player_faith(group_id, player.player_id, faith_name)
                if not updated:
                    raise RuntimeError('命途写入失败')
                # 命途换了之后，原具体信仰可能已不属于新命途，对账清掉；
                # 对账失败必须整笔回滚，避免「命途新、具体信仰旧」的矛盾档案。
                await self._reconcile_specific_faith(group_id, player.player_id, faith_name)
        except RuntimeError:
            logger.exception(f'[Faith] 立誓写入失败: {player_name}')
            return False, "设置失败，请重试。"

        # 榜单会显示信仰，改了必须失效缓存
        self.invalidate_leaderboard_cache(group_id)
        oathbreaker_tag = "（弃誓者）" if updated.oathbreaker else ""
        return True, f"立誓成功! {player_name}{oathbreaker_tag} 的信仰: {faith_name}"

    async def _reconcile_specific_faith(
        self, group_id: str, player_id: str, path: Optional[str]
    ) -> None:
        """让具体信仰与命途保持一致。

        命途被清空（弃誓不留新信仰）或与具体信仰所属命途不符时，清掉具体信仰。
        否则会出现「信仰：None | 繁荣」「信仰：文明 | 繁荣」这类自相矛盾的展示，
        按具体信仰取主题文案时键也会对不上。
        """
        player = await self.db.get_player(group_id, player_id)
        if not player or not player.specific_faith:
            return
        if path and FAITH_TO_PATH.get(player.specific_faith) == path:
            return
        updated = await self.db.set_player_specific_faith(group_id, player_id, None)
        if updated is None:
            raise RuntimeError('具体信仰对账失败')
        logger.info(
            f"[Faith] 具体信仰与命途不一致，已清除: {player.player_name} "
            f"specific={player.specific_faith} path={path}"
        )

    async def abandon_oath(
        self,
        group_id: str,
        player_name: str,
        new_faith: Optional[str],
        config: dict,
    ) -> tuple[bool, str]:
        """
        Mark a player as oathbreaker. Optionally set new faith.
        Returns (success, message).
        """
        # Check player exists
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return False, PLAYER_NOT_FOUND.format(name=player_name)

        # Check player has a faith to abandon
        if not player.faith:
            return False, f"{player_name}尚无信仰，无誓可弃。"

        # 弃誓文案按「具体信仰」取（3.10.1 起固定为代码常量）。
        # player.faith 存的是 6 命途，没有具体信仰时（名片里只有命途）
        # 直接回退到内置兜底文案。
        current_faith = player.faith
        specific_faith = player.specific_faith
        oath_text = OATH_TEXTS.get(specific_faith or "") or patron_abandoned_oath(
            player_name, specific_faith or current_faith
        )
        oath_text = render_template(oath_text, {"name": player_name})

        # Validate new faith if provided
        if new_faith and not Player.validate_faith(new_faith):
            return False, f"无效命途: {new_faith}。可选: {'/'.join(VALID_PATHS)}"

        # Set oathbreaker + optional faith change（与具体信仰对账同一事务：
        # 任一步失败都整体回滚，不能出现「已弃誓但具体信仰还在」的半成品）
        try:
            async with self.db.transaction():
                updated = await self.db.set_oathbreaker(group_id, player.player_id, new_faith)
                if not updated:
                    raise RuntimeError('弃誓写入失败')
                # 弃誓未指定新命途时命途会被清空，此时具体信仰也必须一起清，
                # 否则玩家档案会显示成「信仰：None | 繁荣」
                await self._reconcile_specific_faith(group_id, player.player_id, new_faith)
        except RuntimeError:
            logger.exception(f'[Faith] 弃誓写入失败: {player_name}')
            return False, "弃誓失败，请重试。"

        # 榜单会显示"弃誓者"标记 → 失效缓存
        self.invalidate_leaderboard_cache(group_id)

        result_parts = [oath_text]
        if new_faith:
            result_parts.append(f"\n{player_name} 的信仰已改为：{new_faith}（弃誓者）")
        else:
            result_parts.append(f"\n{player_name} 已被标记为弃誓者。")

        return True, "\n".join(result_parts)

    async def reset_scores(
        self, group_id: str, player_name: str, operator_id: str,
    ) -> tuple[bool, str]:
        """把玩家双积分重置为初始值。

        读当前分与写回在同一事务里完成；否则并发录入/祷词会在两者之间加分，
        重置写入的相对增量会把最终分带偏（不再是初始值）。
        """
        async with self.db.transaction():
            player = await self.db.get_player_by_name(group_id, player_name)
            if not player:
                return False, f"在本宇宙未寻找到（{player_name}）"
            updated = await self.db.update_scores(
                group_id, player.player_id,
                constants.INIT_LADDER_SCORE - player.ladder_score,
                constants.INIT_PILGRIMAGE_SCORE - player.pilgrimage_score,
                operator_id, "管理员重置", commit=False,
            )
            if not updated:
                return False, f"重置 {player_name} 失败：该玩家已不在本宇宙。"
        self.invalidate_leaderboard_cache(group_id)
        return True, (
            f"已重置玩家 {player_name} 的积分"
            f"（天梯: {constants.INIT_LADDER_SCORE}, 觐见: {constants.INIT_PILGRIMAGE_SCORE}）。"
        )

    async def register_player(
        self,
        group_id: str,
        player_name: str,
        faith_name: str,
        class_name: str,
        ladder_score: int,
        pilgrimage_score: int,
        operator_id: str,
        qq_id: Optional[str] = None,
        specific_faith: Optional[str] = None,
    ) -> tuple[bool, str]:
        """
        Register a new player with class, faith, and initial scores.
        Optionally bind a QQ ID to the new player (one QQ ↔ one player per group).
        Returns (success, message).
        All operations are committed atomically.
        """
        # Validate class
        if not Player.validate_class(class_name):
            return False, f"无效职业: {class_name}。可选: {'/'.join(VALID_CLASSES)}"

        # Validate faith
        if not Player.validate_faith(faith_name):
            return False, f"无效命途: {faith_name}。可选: {'/'.join(VALID_PATHS)}"

        qq_id = str(qq_id) if qq_id else None
        if qq_id and not is_canonical_qq(qq_id):
            return False, "无效 QQ 号。"
        try:
            async with self.db.transaction():
                if await self.db.get_player_by_name(group_id, player_name):
                    return False, f"玩家 {player_name} 已存在，无法重复录入。"
                owner = await self.db.get_player_by_qq(group_id, qq_id) if qq_id else None
                if owner:
                    return False, f"QQ {qq_id} 已被玩家 {owner.player_name} 绑定。"
                player_id = await self.db.insert_player(group_id, player_name, qq_id)
                if not await self.db.set_player_class(
                    group_id, player_id, class_name, faith_name, commit=False,
                ):
                    raise RuntimeError('注册职业写入失败')
                if specific_faith and not await self.db.set_player_specific_faith(
                    group_id, player_id, specific_faith, commit=False,
                ):
                    raise RuntimeError('注册信仰写入失败')
                if not await self.db.update_scores(
                    group_id, player_id, ladder_score, pilgrimage_score,
                    operator_id, f"录入玩家: {player_name}", commit=False,
                ):
                    raise RuntimeError('注册初始积分写入失败')
        except aiosqlite.IntegrityError:
            return False, "玩家名或 QQ 编号存在冲突，注册回退。"

        # 新玩家会影响榜单名次，必须失效缓存（否则榜单最多陈旧 30 秒）
        self.invalidate_leaderboard_cache(group_id)

        # 尝试使用信仰专属文案
        try:
            from astrbot_plugin_faith_ladder.faith_messages import (
                FAITH_MESSAGES, GENERIC_GOD_MESSAGES, god_lore_line,
            )
            import random
            # 按具体信仰取文案；FAITH_MESSAGES 的键是 16 个具体信仰，
            # 而 faith_name 是 6 个命途之一，直接用它查永远查不到，只能退回通用文案
            faith_key = specific_faith or faith_name
            faith_messages = FAITH_MESSAGES.get(faith_key, {}).get("register_success", [])
            if not faith_messages:
                faith_messages = GENERIC_GOD_MESSAGES.get("register_success", [])
            if faith_messages:
                flavor_text = random.choice(faith_messages)
                body = (
                    f"「{player_name}」踏入信仰之途\n"
                    f"职业: {class_name} \n"
                    f" {format_faith_line(faith_name, specific_faith)}\n"
                    f"登神之路: {ladder_score}\n"
                    f"觐见之梯: {pilgrimage_score}\n"
                    f"{flavor_text}"
                )
                # 神明定称号 / 谕行（原文）。原著没给出表述的信仰为 None，不追加。
                lore_line = god_lore_line(faith_key)
                if lore_line:
                    body += f"\n{lore_line}"
                return True, body
        except Exception as e:
            # 这里抛错会静默改用下面那套默认文案——玩家的注册回复神不知鬼不觉地
            # 少了神明定称号那几行，而配置里"明明配着信仰文案"。
            logger.warning(f"[Register] 信仰专属文案渲染失败，改用默认文案: {e}")

        # 回退到默认文案
        ladder_tag = "凡人之始" if ladder_score == 1000 else ""
        pilgrimage_tag = "初窥门径" if pilgrimage_score == 100 else ""
        tags = []
        if ladder_tag:
            tags.append(f"—— {ladder_tag}")
        if pilgrimage_tag:
            tags.append(f"—— {pilgrimage_tag}")

        return True, (
            f"「{player_name}」踏入信仰之途\n"
            f"职业: {class_name} \n"
            f" {format_faith_line(faith_name, specific_faith)}\n"
            f"登神之路: {ladder_score} {' '.join(tags[:1])}\n"
            f"觐见之梯: {pilgrimage_score} {' '.join(tags[1:])}\n"
            f"愿神明不要愚弄你。"
        )

    # === 批量录入 ===

    # 紧凑格式：每行一个玩家
    #   玩家名 [道具...] 天梯分 觐见分 [信仰点N]
    # 规则见 convert_compact_batch_text 的 docstring。
    _COMPACT_FAITH_LABEL = "信仰点"
    _COMPACT_NAME_DELIMS = "【】，,：:"
    # 按名查玩家时的单批数量上限（SQLite 变量数有限，常见批量仍是一条 IN 查询）
    _COMPACT_LOOKUP_CHUNK = 500

    @staticmethod
    def _parse_compact_int(token: str) -> Optional[int]:
        """紧凑格式的整数 token（天梯分/觐见分/数量猜测）；不合法返回 None。

        只对数字 token 做 NFKC 折叠（全角符号/数字），玩家名与道具名绝不折叠。
        """
        folded = to_halfwidth(token)
        if not re.fullmatch(r'[+-]?\d+', folded):
            return None
        try:
            return int(folded)
        except ValueError:
            return None

    async def convert_compact_batch_text(
        self, group_id: str, text: str
    ) -> Tuple[Optional[str], Optional[str]]:
        """把逐行紧凑格式转成可复制回「批量录入」的多行标准标签块；有坏行则整批报错。

        紧凑格式（每行一个玩家）：`玩家名 [道具...] 天梯分 觐见分 [信仰点N]`，
        例：`玩家1 道具1 16 2 信仰点100`。
        转换结果（每标签一行，块后空一行）：
            【玩家：玩家1】/【获得道具：道具1】/【信仰点+100】/【登神之路+16】/
            【觐见之梯+2】/【当前登神之路得分：1016】/【当前觐见之梯得分：102】

        规则：
        - 天梯分/觐见分是增量（支持 +/- 与全角），必须写在剩余字段的最后两位。
        - 信仰点必须带「信仰点」标签（信仰点100/+100/-20/ 100 等；0 不生成标签），
          可写在行内任意位置。
        - 道具可留空/写「无」，沿用标准格式写法（等级、*N 数量、空格分隔多道具）；
          纯数字 token 会拒绝（数量要写成 铁剑*2）。
        - 空行忽略；行号按物理行计。校验全部通过后才查库。
        - 当前得分 = 转换时 DB 当前分 + 本行增量（负分/零增量照算），同批同一玩家
          多行按文本顺序累加；玩家不在本群时省略两行当前得分，块尾追加
          【未找到此玩家】。当前得分只是转换时快照，不参与解析。
        - 返回 (转换文本, 错误)；没有任何非空行时返回 (None, None)。
        """
        # 只校验、不折叠玩家名/道具名：它们要按原文进库。删除/拆块分隔符也一律拒绝，
        # 否则一个紧凑 token 拼进标准块后可能多切出一个「玩家：」块。
        entries: List[Dict[str, Any]] = []
        for lineno, raw_line in enumerate(text.splitlines(), 1):
            line = raw_line.strip()
            if not line:
                continue
            tokens = line.split()
            if len(tokens) < 3:
                return None, (
                    f"第 {lineno} 行格式不正确：至少需要「玩家名 天梯分 觐见分」三项"
                    "（道具可留空）。"
                )

            # 先摘出信仰点 token（单 token 或「信仰点 100」两 token）
            faith_delta = 0
            faith_seen = False
            rest_tokens: List[str] = []
            i = 1
            while i < len(tokens):
                folded = to_halfwidth(tokens[i])
                if folded.startswith(self._COMPACT_FAITH_LABEL):
                    rest = folded[len(self._COMPACT_FAITH_LABEL):]
                    if rest == "":
                        # 「信仰点 100」：标签与数字分两个 token
                        if i + 1 < len(tokens):
                            value = self._parse_compact_int(tokens[i + 1])
                            if value is not None:
                                if faith_seen:
                                    return None, f"第 {lineno} 行格式不正确：信仰点只能写一个。"
                                faith_seen = True
                                faith_delta = value
                                i += 2
                                continue
                        return None, (
                            f"第 {lineno} 行格式不正确：信仰点写法不对，"
                            "应写成「信仰点100」「信仰点+100」或「信仰点-20」。"
                        )
                    if rest[0] in "+-:" or rest[0].isdigit():
                        # 「信仰点100 / 信仰点+100 / 信仰点-20 / 信仰点:100」
                        match = re.fullmatch(r':?([+-]?)(\d+)', rest)
                        if not match:
                            return None, (
                                f"第 {lineno} 行格式不正确：信仰点写法不对，"
                                "应写成「信仰点100」「信仰点+100」或「信仰点-20」。"
                            )
                        if faith_seen:
                            return None, f"第 {lineno} 行格式不正确：信仰点只能写一个。"
                        faith_seen = True
                        sign = -1 if match.group(1) == '-' else 1
                        faith_delta = sign * int(match.group(2))
                        i += 1
                        continue
                rest_tokens.append(tokens[i])
                i += 1

            # 玩家名：整个 token 被【…】包住时剥掉外层（与标准格式的【玩家：【吃鱼】】一致）
            raw_name = tokens[0]
            name = raw_name
            if name.startswith('【') and name.endswith('】'):
                name = name[1:-1]
            if not name or any(ch in name for ch in self._COMPACT_NAME_DELIMS):
                return None, (
                    f"第 {lineno} 行格式不正确：玩家名不能为空或包含"
                    "【】，,：: 等分隔符。"
                )

            remaining = [raw_name] + rest_tokens
            if len(remaining) < 3:
                return None, (
                    f"第 {lineno} 行格式不正确：至少需要「玩家名 天梯分 觐见分」三项"
                    "（道具可留空）。"
                )
            ladder_delta = self._parse_compact_int(remaining[-2])
            pilgrimage_delta = self._parse_compact_int(remaining[-1])
            if ladder_delta is None or pilgrimage_delta is None:
                return None, (
                    f"第 {lineno} 行格式不正确：天梯分、觐见分必须是整数"
                    f"（当前：{remaining[-2]} {remaining[-1]}）。"
                )

            item_tokens = remaining[1:-2]
            for tok in item_tokens:
                if (
                    '【' in tok
                    or '】' in tok
                    or re.search(r'玩家[：:]', tok)
                ):
                    return None, (
                        f"第 {lineno} 行格式不正确：道具名不能包含【】或「玩家：」。"
                    )
                if self._parse_compact_int(tok) is not None:
                    return None, (
                        f"第 {lineno} 行格式不正确：道具字段不能是纯数字「{tok}」"
                        "（数量请写成「铁剑*2」；要写信仰点请用「信仰点100」）。"
                    )

            entries.append({
                "name": name,
                "item_text": " ".join(item_tokens),
                "faith_delta": faith_delta,
                "ladder_delta": ladder_delta,
                "pilgrimage_delta": pilgrimage_delta,
            })

        if not entries:
            return None, None

        # 校验全部通过后才查库（坏行不产生任何查询）；按名批量查一次/每批 500 人
        unique_names = list(dict.fromkeys(e["name"] for e in entries))
        players: Dict[str, Player] = {}
        for i in range(0, len(unique_names), self._COMPACT_LOOKUP_CHUNK):
            chunk = unique_names[i:i + self._COMPACT_LOOKUP_CHUNK]
            players.update(await self.db.get_players_by_names(group_id, chunk))

        # 同批同一玩家多行按文本顺序累加当前得分（与 batch_add_scores 顺序执行一致）
        running: Dict[str, Tuple[int, int]] = {}
        blocks: List[str] = []
        for entry in entries:
            name = entry["name"]
            player = players.get(name)
            lines = [f"【玩家：{name}】"]
            if entry["item_text"]:
                lines.append(f"【获得道具：{entry['item_text']}】")
            if entry["faith_delta"]:
                lines.append(f"【信仰点{entry['faith_delta']:+d}】")
            lines.append(f"【登神之路{entry['ladder_delta']:+d}】")
            lines.append(f"【觐见之梯{entry['pilgrimage_delta']:+d}】")
            if player is None:
                lines.append("【未找到此玩家】")
            else:
                base_ladder, base_pilgrimage = running.get(
                    name, (player.ladder_score, player.pilgrimage_score)
                )
                new_ladder = base_ladder + entry["ladder_delta"]
                new_pilgrimage = base_pilgrimage + entry["pilgrimage_delta"]
                running[name] = (new_ladder, new_pilgrimage)
                lines.append(f"【当前登神之路得分：{new_ladder}】")
                lines.append(f"【当前觐见之梯得分：{new_pilgrimage}】")
            blocks.append("\n".join(lines))

        # 每名玩家块后空一行（含最后一块），方便复制后区分区块
        return "\n\n".join(blocks) + "\n\n", None

    def parse_batch_scores(self, text: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """解析批量录入文本，提取玩家名、分数和道具。

        支持格式示例：
            【玩家：XXX 表现评分：A+】
            【登神之路+16】
            【觐见之梯+2】
            【信仰点+100】
            【获得道具：共生噬刃（C级）】
            【获得道具：生命药水】

        返回 (解析结果列表, 错误信息)。
        每个结果项: {"name": str, "ladder_delta": int, "pilgrimage_delta": int,
                     "faith_delta": int, "items": [str, ...]}
        """
        results = []
        # 按 "玩家：" 或 "玩家:" 分割，每段对应一个玩家的区块
        parts = re.split(r'玩家[：:]', text)

        for part in parts[1:]:  # 跳过第一段（"玩家："之前的内容）
            # 提取玩家名：
            # - 如果以 【 开头，提取到对应的 】 为止（支持带括号的名字如【吃鱼】）
            # - 否则取第一个空白/分隔符之前的内容
            stripped = part.lstrip()
            if stripped.startswith('【'):
                bracket_match = re.match(r'【(.+?)】', stripped)
                name = bracket_match.group(1) if bracket_match else None
            else:
                name_match = re.match(r'([^\s】，,：:]+)', stripped)
                name = name_match.group(1) if name_match else None

            if not name:
                continue

            # 提取天梯积分（只认 "登神之路"）
            # 正负号与冒号都是可选的：文档一直这么承诺，但正则强制要求 [+-]，
            # 于是「【登神之路 16】」被静默当成 0（若这是该玩家唯一的数据，整块还会被丢弃）
            # 加减号还额外认全角（＋U+FF0B / －U+FF0D）——中文输入法下很常见，
            # 而正则里的 `\d` 本来就匹配全角数字，所以只有符号是缺口。
            # 字符类里连字符**必须放首位**：写成 [+-＋－] 会被当成 "+ 到 ＋" 的区间，
            # 而 U+002B..U+FF0B 覆盖了全部 ASCII 数字，` 16` 的 1 会被吃成符号
            # （tests/test_review_fixes.py 的 test_sign_is_optional 逮到过）。
            ladder_match = re.search(r'登神之路[:：]?\s*([-+＋－]?)\s*(\d+)', part)
            if ladder_match:
                sign = -1 if to_halfwidth(ladder_match.group(1)) == '-' else 1
                ladder_delta = sign * int(ladder_match.group(2))
            else:
                ladder_delta = 0

            # 提取觐见之梯分数（号与冒号同样可选，字符类的连字符同样放首位）
            pilgrimage_match = re.search(r'觐见之梯[:：]?\s*([-+＋－]?)\s*(\d+)', part)
            if pilgrimage_match:
                sign = -1 if to_halfwidth(pilgrimage_match.group(1)) == '-' else 1
                pilgrimage_delta = sign * int(pilgrimage_match.group(2))
            else:
                pilgrimage_delta = 0

            # 提取信仰点（【信仰点+100】；符号必填，避免“当前信仰点：1128”被当增量）
            faith_match = re.search(r'信仰点[:：]?\s*([-+＋－])\s*(\d+)', part)
            if faith_match:
                sign = -1 if to_halfwidth(faith_match.group(1)) == '-' else 1
                faith_delta = sign * int(faith_match.group(2))
            else:
                faith_delta = 0

            # 提取道具（【获得道具：名称】，空格分隔多个道具，数量写作 *N 或 ×N）
            # 捕获限制在单行且遇 【 即止：否则一个缺 】 的畸形块会吞掉后续
            # 「【登神之路+16】」并把「【登神之路+16」当成道具名
            raw_items = re.findall(r'获得道具[：:]\s*([^】\n【]+)', part)
            items = []
            for raw in raw_items:
                # 按空格分隔多个道具
                for item in raw.split():
                    item = item.strip()
                    if not item or item == "无":
                        continue
                    # 数量标记位置不限：'测试*10（b）' 与 '测试（b）*10' 都识别
                    name_part, qty = extract_item_quantity(item)
                    if qty is None:
                        qty = 1
                    if qty > MAX_ITEM_QUANTITY:
                        # 展开 qty 次会占用大量内存（*2000000 约 32MB），直接判为无效
                        logger.warning(
                            f"[BatchEntry] 数量过大已忽略: {item}（上限 {MAX_ITEM_QUANTITY}）"
                        )
                        continue
                    if name_part and qty > 0:
                        # 展开 qty 次，让下游 Counter 正确统计
                        items.extend([name_part] * qty)

            if ladder_delta != 0 or pilgrimage_delta != 0 or faith_delta != 0 or items:
                results.append({
                    "name": name,
                    "ladder_delta": ladder_delta,
                    "pilgrimage_delta": pilgrimage_delta,
                    "faith_delta": faith_delta,
                    "items": items,
                })

        if not results:
            return [], "未从文本中解析到有效数据，请检查格式是否正确。"

        return results, None

    async def batch_add_scores(
        self,
        group_id: str,
        parsed_list: List[Dict[str, Any]],
        operator_id: str,
        changed_players: Optional[list] = None,
    ) -> Tuple[int, List[str], List[str]]:
        """批量录入积分和道具。所有更新在一个事务内完成。

        返回 (成功人数, 成功详情列表, 跳过玩家名列表)。
        changed_players：可选列表；积分确有变化时把更新后的 Player append 进去，
        供指令层在事务提交后同步群名片（返回值保持 3 元组不变）。
        """
        success_count = 0
        success_details = []
        skipped = []
        if changed_players is None:
            changed_players = []

        try:
            # 整个批次一个事务：中途失败整体回滚，且块内不会被别的命令提交掉半步
            async with self.db.transaction():
                for entry in parsed_list:
                    name = entry["name"]
                    ladder_delta = entry["ladder_delta"]
                    pilgrimage_delta = entry["pilgrimage_delta"]
                    faith_delta = int(entry.get("faith_delta", 0) or 0)
                    items = entry.get("items", [])

                    # Check if player exists
                    player = await self.db.get_player_by_name(group_id, name)
                    if not player:
                        skipped.append(name)
                        continue

                    # Update scores (without individual commit — deferred to end of batch)
                    scores_changed = ladder_delta != 0 or pilgrimage_delta != 0
                    if scores_changed:
                        updated = await self.db.update_scores(
                            group_id, player.player_id,
                            ladder_delta, pilgrimage_delta,
                            operator_id, "批量录入",
                            commit=False
                        )
                    else:
                        updated = player
                    if not updated:
                        skipped.append(name)
                        continue

                    # 信仰点：负数余额不足时不扣，但该条仍算已结算并写明细
                    faith_applied = 0
                    faith_note = ""
                    if faith_delta:
                        if abs(faith_delta) > constants.FAITH_POINTS_MAX_ADMIN_DELTA:
                            faith_note = (
                                f"信仰点单次最多 {constants.FAITH_POINTS_MAX_ADMIN_DELTA}，未处理"
                            )
                        else:
                            status, faith_balance = await self.db.update_faith_points(
                                group_id, player.player_id, faith_delta,
                                operator_id, "批量录入",
                                commit=False, require_sufficient=(faith_delta < 0),
                            )
                            if status == "ok":
                                faith_applied = faith_delta
                            elif status == "insufficient":
                                faith_note = (
                                    f"信仰点不足（余额 {faith_balance}，需扣 {-faith_delta}），未扣"
                                )
                            elif status == "limit":
                                faith_note = (
                                    f"信仰点余额将达上限（{constants.FAITH_POINTS_MAX_BALANCE}），未加"
                                )
                            elif status == "not_found":
                                skipped.append(name)
                                continue
                            else:
                                faith_note = "信仰点变更失败"

                    # Add items (count occurrences of each (base_name, grade) pair)
                    item_details = []
                    item_rejected = []
                    capacity = self.inventory_capacity()
                    if items:
                        from collections import Counter
                        # 解析每个道具的基础名和等级，按 (base_name, grade) 分组计数
                        parsed_items = []
                        for raw in items:
                            base_name, grade = parse_item_full_name(raw)
                            parsed_items.append((base_name, grade))
                        item_counts = Counter(parsed_items)
                        for (base_name, grade), qty in item_counts.items():
                            added = await self.db.add_item_capped(
                                group_id, player.player_id, base_name, qty,
                                capacity=capacity, grade=grade,
                            )
                            if added:
                                item_details.append(format_item_display(base_name, grade, qty))
                            else:
                                item_rejected.append(
                                    format_item_display(base_name, grade, qty)
                                )

                    # 全是被拒道具时也要留一行：否则玩家看不到"为什么没收到"
                    if updated or item_details or item_rejected or faith_applied or faith_note:
                        success_count += 1
                        if scores_changed:
                            # 同一玩家整批多次出现时按顺序都记下，调用方按 player_id
                            # 去重并取最后一份（那才是事务提交后的最终分数）
                            changed_players.append(updated)
                        parts = []
                        if ladder_delta != 0 or pilgrimage_delta != 0:
                            ladder_str = f"+{ladder_delta}" if ladder_delta >= 0 else str(ladder_delta)
                            pilgrimage_str = f"+{pilgrimage_delta}" if pilgrimage_delta >= 0 else str(pilgrimage_delta)
                            parts.append(f"登神之路{ladder_str}, 觐见之梯{pilgrimage_str}")
                        if faith_applied:
                            faith_str = f"+{faith_applied}" if faith_applied >= 0 else str(faith_applied)
                            parts.append(f"信仰点{faith_str}")
                        if faith_note:
                            parts.append(faith_note)
                        if item_details:
                            parts.append(f"道具: {', '.join(item_details)}")
                        if item_rejected:
                            # 积分照常写入：容量只影响道具，不该让整块结算失败
                            parts.append(
                                f"储物空间已满（上限 {capacity} 种），未放入: "
                                f"{', '.join(item_rejected)}"
                            )
                        success_details.append(f"  {name}: {', '.join(parts)}")

        except Exception as e:
            logger.error(f"Batch update failed, rolling back: {e}")
            # 事务回滚后这些更新快照已失效，不能拿去同步群名片
            changed_players.clear()
            # 返回空的 skipped：调用方据此区分「事务失败」与「玩家全都不存在」
            # （后者会带回具体名字）。此前把所有人塞进 skipped，界面上会被误报成
            # 「以下玩家不存在，已跳过」，掩盖了真正的数据库错误。
            return 0, [], []

        # 失效排行榜缓存（批量录入后排行榜可能变化）
        if success_count > 0:
            self.invalidate_leaderboard_cache(group_id)

        return success_count, success_details, skipped

    # === 储物空间 ===

    # 储物空间容量兜底（种；未注入配置读取器、或配置值坏掉时使用）。
    # 实际值由 inventory_capacity 决定，0 表示不限制。
    INVENTORY_CAPACITY = 50

    def inventory_capacity(self) -> int:
        """当前储物空间容量（道具种类数）。0 = 不限制。

        配置读不到或类型不对时回落内置默认值：容量判定绝不能因为一个坏配置
        变成"谁都不能再加道具"（负数）或异常抛出。
        """
        try:
            return max(0, int(cfg_get(self._config(), "inventory_capacity")))
        except (TypeError, ValueError):
            return self.INVENTORY_CAPACITY

    async def inventory_has_room(self, group_id: str, player_id: str,
                                 item_name: str, grade: Optional[str] = None) -> bool:
        """判断这件道具能否放进该玩家的储物空间（已有同种一律可以）。

        只用于**给玩家看的事前预检**（赠送发送方）；真正的写入仍由 DB 的
        add_item_capped 判定，预检与写入之间库存可能变化。
        """
        capacity = self.inventory_capacity()
        if capacity <= 0:
            return True
        species, exists = await self.db.inventory_state(group_id, player_id, item_name, grade)
        return exists or species < capacity

    async def get_inventory_text(self, group_id: str, player_name: str) -> Optional[str]:
        """查询玩家储物空间。返回格式化文本，玩家不存在返回 None。"""
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return None
        items = await self.db.get_player_items(group_id, player.player_id)
        return format_inventory(
            player_name, items, capacity=self.inventory_capacity()
        )

    async def give_items(self, group_id: str, player_name: str, items: List[Tuple[str, int]]) -> Tuple[bool, str, List[str]]:
        """赐予道具。items: [(道具名（可能含等级）, 数量), ...]，数量必须为正。

        返回 (成功, 消息, 因储物空间已满而未放入的道具展示串)。
        满了只拦「新增一种」：已持有的同种道具照常叠加（见 add_item_capped）。
        """
        async with self.db.transaction():
            player = await self.db.get_player_by_name(group_id, player_name)
            if not player:
                return False, PLAYER_NOT_FOUND.format(name=player_name), []
            if any(quantity <= 0 for _, quantity in items):
                return False, "数量必须为正整数", []
            # 形如「(B)」的输入会解析出空基础名，落库后是一个没有名字的道具
            if any(not (parse_item_full_name(raw)[0] or "").strip() for raw, _ in items):
                return False, "道具名不能为空", []
            capacity = self.inventory_capacity()
            details = []
            rejected = []
            for raw_name, quantity in items:
                base_name, grade = parse_item_full_name(raw_name)
                added = await self.db.add_item_capped(
                    group_id, player.player_id, base_name, quantity,
                    capacity=capacity, grade=grade,
                )
                if added:
                    details.append(format_item_display(base_name, grade, quantity))
                else:
                    rejected.append(format_item_display(base_name, grade, quantity))

            msg_parts = []
            if details:
                msg_parts.append(f"已赐予 {player_name}: {', '.join(details)}")
            if rejected:
                msg_parts.append(
                    f"储物空间已满（上限 {capacity} 种），以下道具未放入: {', '.join(rejected)}"
                )
            if not msg_parts:
                return False, "未能放入任何道具。", rejected
            return bool(details), "\n".join(msg_parts), rejected

    async def take_items(self, group_id: str, player_name: str, items: List[Tuple[str, Optional[int]]]) -> Tuple[bool, str]:
        """收回道具。items: [(道具名（可能含等级）, 数量或None), ...]。None=全部收回。

        等级匹配规则：显式写了等级（如「铁剑（A级）」）就只收回那一行；没写等级时
        优先收回"无等级"那一行，没有才退而取同名中等级最低的一行。
        （同名不同等级现在是独立行，不再有"按名字匹配到哪行都行"的余地）
        """
        async with self.db.transaction():
            player = await self.db.get_player_by_name(group_id, player_name)
            if not player:
                return False, PLAYER_NOT_FOUND.format(name=player_name)
            success_details = []
            fail_details = []
            extra_notes = []  # 「全部收回」时同名其它等级的提示
            # 一次读全量，循环内只改本地副本：此前每件道具都要重查一遍玩家的全部道具
            # （收回 N 件 = N 次全表查询）。副本里的行与 found_items 共享同一个 dict，
            # 因此同一件道具被请求两次时，第二次看到的是扣减后的数量。
            inventory = list(await self.db.get_player_items(group_id, player.player_id))
            for raw_name, quantity in items:
                base_name, grade = parse_item_full_name(raw_name)
                found_items = [i for i in inventory if i["item_name"] == base_name]
                match = self._pick_item_row(found_items, grade)
                if not match:
                    fail_details.append(f"收回失败：{player_name} 没有道具 {base_name}")
                    continue
                actual_grade = match["grade"]
                actual_qty = match["quantity"]
                if quantity is not None and quantity <= 0:
                    fail_details.append(f"收回失败：{base_name} 的数量必须为正整数")
                    continue
                if quantity is not None and quantity > actual_qty:
                    fail_details.append(f"收回失败：{player_name} 的 {base_name} 只有 {actual_qty} 个")
                    continue
                if not await self.db.remove_item(group_id, player.player_id, base_name, quantity,
                                                 grade=actual_grade, require_sufficient=True):
                    # 预读与扣减之间被并发扣走：本地副本已经不准，重读一次再继续
                    inventory = list(await self.db.get_player_items(group_id, player.player_id))
                    fail_details.append(f"收回失败：{player_name} 的 {base_name} 数量不足（可能刚被其他操作扣走）")
                    continue
                # 扣减成功，同步本地副本（数量归零就整行移出，避免下一次按"还剩 0 个"报错）。
                # 按身份而不是相等来剔除：dict 相等判定在语义上是"另一行也可能相等"，容易读错。
                if quantity is None:
                    inventory = [i for i in inventory if i is not match]
                else:
                    match["quantity"] = actual_qty - quantity
                    if match["quantity"] <= 0:
                        inventory = [i for i in inventory if i is not match]
                if quantity is None:
                    # 全部收回，显示实际收回数量
                    success_details.append(format_item_display(base_name, actual_grade, actual_qty))
                    # 同名其它等级不会被这次操作碰到，明确提示，免得以为已经全清
                    others = [
                        i for i in found_items
                        if (i["item_name"], i["grade"]) != (base_name, actual_grade)
                    ]
                    if others:
                        more = "、".join(
                            format_item_display(i["item_name"], i["grade"], i["quantity"])
                            for i in others
                        )
                        extra_notes.append(f"{base_name} 另有 {more}，本次未收回")
                else:
                    success_details.append(format_item_display(base_name, actual_grade, quantity))

            result_msg = (
                f"已从 {player_name} 收回: {', '.join(success_details)}"
                if success_details else "\n".join(fail_details)
            )
            if extra_notes:
                result_msg += "\n（" + "；".join(extra_notes) + "，如需收回请写明等级）"
            if not success_details:
                return False, result_msg
            if not fail_details:
                return True, result_msg
            return True, result_msg + "\n" + "\n".join(fail_details)

    # === 状态 ===

    async def add_status(
        self, group_id: str, player_name: str, status_name: str, days: int,
        block_actions: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """添加状态。

        block_actions：None = 保持原有阻断项不变；字符串 = 覆盖（空串清除）。
        """
        # 读玩家与写状态同一事务：删号/换绑与指令交叉时不能写出无主状态行。
        async with self.db.transaction():
            player = await self.db.get_player_by_name(group_id, player_name)
            if not player:
                return False, PLAYER_NOT_FOUND.format(name=player_name)
            await self.db.add_status(group_id, player.player_id, status_name, days, block_actions)
            await self.db.commit()
        tail = ""
        if block_actions is not None:
            from astrbot_plugin_faith_ladder.commands.gate import format_block_actions
            shown = format_block_actions(block_actions)
            tail = f"，禁止：{shown}" if shown else "，已清除阻断项"

        # 写明来源与期限：状态名与某个信仰同名时，视作那位神明降下的
        from datetime import datetime, timedelta
        from astrbot_plugin_faith_ladder.db_manager import BEIJING_TZ
        from astrbot_plugin_faith_ladder.models import VALID_FAITHS
        until = (datetime.now(BEIJING_TZ) + timedelta(days=days)).strftime("%m月%d日")
        source = f"由【{status_name}】降下" if status_name in VALID_FAITHS else "由神明的意志降下"
        return True, (
            f"已为 {player_name} 添加状态「{status_name}」\n"
            f"{source}，至 {until}（{days}天{tail}）"
        )

    async def remove_status(self, group_id: str, player_name: str, status_name: str) -> Tuple[bool, str]:
        """移除指定状态。"""
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return False, PLAYER_NOT_FOUND.format(name=player_name)
        found = await self.db.remove_status(group_id, player.player_id, status_name)
        await self.db.commit()
        if found:
            return True, f"已移除 {player_name} 的状态 [{status_name}]"
        return False, f"{player_name} 没有状态 [{status_name}]"

    async def clear_statuses(self, group_id: str, player_name: str) -> Tuple[bool, str]:
        """清除所有状态。"""
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return False, PLAYER_NOT_FOUND.format(name=player_name)
        count = await self.db.clear_statuses(group_id, player.player_id)
        await self.db.commit()
        return True, f"已清除 {player_name} 的 {count} 个状态"

    async def rename_status(
        self, group_id: str, player_name: str, old_name: str, new_name: str
    ) -> Tuple[bool, str]:
        """把玩家的某个状态改名。

        目标名已存在时合并（到期时间取更晚的，阻断项与来源保留目标行原有的）——
        诸神显式要求改名就该被执行，但不能因此缩短一条惩罚、也不能把队伍状态
        从祈愿组队手里转到诸神名下。
        """
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return False, PLAYER_NOT_FOUND.format(name=player_name)

        result = await self.db.rename_status(group_id, player.player_id, old_name, new_name)
        if result == "not_found":
            return False, f"{player_name} 没有状态 [{old_name}]"
        await self.db.commit()

        if result == "merged":
            return True, (
                f"已把 {player_name} 的状态 [{old_name}] 改名为「{new_name}」，"
                f"并与原有的同名状态合并（到期时间取更晚的，阻断项保留原有的）"
            )
        return True, f"已把 {player_name} 的状态 [{old_name}] 改名为「{new_name}」"

    # === 赠送道具 ===

    @staticmethod
    def _pick_item_row(found_items: List[dict], grade: Optional[str]) -> Optional[dict]:
        """从同名道具的各等级行里挑出本次要操作的那一行。

        - 指定 grade（含 `''`＝"有括号但非标准等级"）→ 精确匹配该等级
        - 未指定等级 → 优先"无等级"那一行；没有再取等级最低的一行

        `get_player_items` 按等级**降序**返回，所以此前 `deduct_item` 直接取首项时，
        「赠送道具 Bob 铁剑」会优先扣掉 `铁剑（A级）`；`take_items` 则各写了一份
        类似逻辑。统一到这里，两处行为一致。
        """
        if grade is not None:
            return next((i for i in found_items if i["grade"] == grade), None)
        no_grade = next((i for i in found_items if i["grade"] is None), None)
        return no_grade or (found_items[-1] if found_items else None)

    async def send_gift(
        self, group_id: str, sender_id: str, sender_name: str,
        receiver_id: str, receiver_name: str,
        raw_item_name: str, quantity: int,
    ) -> GiftSendOutcome:
        return await self.gifts.send_gift(
            group_id, sender_id, sender_name, receiver_id, receiver_name, raw_item_name, quantity,
        )

    async def deduct_item(
        self, group_id: str, player_id: str, player_name: str,
        raw_item_name: str, quantity: int, commit: bool = True,
    ) -> Tuple[bool, str, Optional[str], Optional[str]]:
        """扣除道具。返回 (success, msg, base_name, grade)。
        输入 raw_item_name 可含等级，如 '共生噬刃（C级）'。
        未指定等级时优先扣"无等级"那一行（见 _pick_item_row），
        不会去动同名的更高等级道具。
        数量必须为正：负数量在 SQL 里会变成「增加」，等于凭空造道具。

        commit=False 供赠送事务使用：调用方负责整体提交/回滚。
        """
        if quantity <= 0:
            return False, "数量必须为正整数", None, None
        base_name, input_grade = parse_item_full_name(raw_item_name)
        items = await self.db.get_player_items(group_id, player_id)
        match = self._pick_item_row(
            [i for i in items if i["item_name"] == base_name], input_grade
        )
        if not match:
            return False, f"没有道具: {base_name}", base_name, input_grade
        if match["quantity"] < quantity:
            return False, f"道具不足：你只有 {match['quantity']} 个 {format_item_display(base_name, match['grade'], match['quantity'])}", base_name, input_grade
        if not await self.db.remove_item(group_id, player_id, base_name, quantity,
                                         grade=match["grade"], require_sufficient=True):
            # 预读与扣减之间被并发扣走：按失败返回，调用方会提示或退还
            return False, f"扣除失败：{base_name} 数量不足（可能刚被其他操作扣走），请重试", base_name, match["grade"]
        if commit:
            await self.db.commit()
        return True, f"已扣除 {format_item_display(base_name, match['grade'], quantity)}", base_name, match["grade"]

    async def receive_item(
        self, group_id: str, player_id: str, player_name: str,
        item_name: str, quantity: int, grade: Optional[str] = None,
        capped: bool = False
    ) -> Tuple[bool, str]:
        """接收道具（接收方接受时调用）。数量必须为正，否则不落库。

        capped=False（默认）**不受储物空间容量限制**——所有退回路径（超时退回、
        拒绝退回、接受失败退回、并发落库失败退还）都走这个默认值，否则道具会在
        「已经扣了但退不回去」的路径上凭空消失。
        capped=True 时才按容量判定，供玩家主动接受赠送使用。
        """
        if quantity <= 0:
            return False, "数量必须为正整数"
        capacity = self.inventory_capacity() if capped else 0
        added = await self.db.add_item_capped(
            group_id, player_id, item_name, quantity, capacity=capacity, grade=grade
        )
        if not added:
            return False, (
                f"储物空间已满（上限 {capacity} 种），无法放入新道具 "
                f"{format_item_display(item_name, grade, quantity)}；请先清理或送出后再接受"
            )
        await self.db.commit()
        return True, f"已收到 {format_item_display(item_name, grade, quantity)}"

    async def cleanup_expired_gifts(
        self, max_age_seconds: int = constants.GIFT_TIMEOUT_SECONDS,
        notify: Optional[Callable[[str, str], Awaitable[None]]] = None,
        on_refunded: Optional[Callable[[str, str], None]] = None,
    ) -> int:
        return await self.gifts.cleanup_expired_gifts(max_age_seconds, notify, on_refunded)

    async def clear_items(self, group_id: str, player_name: str, raw_name: Optional[str] = None) -> Tuple[bool, str]:
        """清除储物空间。raw_name=None → 清空全部；指定道具名 → 清除该道具（可含等级）。"""
        player = await self.db.get_player_by_name(group_id, player_name)
        if not player:
            return False, PLAYER_NOT_FOUND.format(name=player_name)
        if raw_name is None:
            count = await self.db.clear_items(group_id, player.player_id)
            return True, f"已清空 {player_name} 的储物空间（{count} 种道具）"
        else:
            base_name, grade = parse_item_full_name(raw_name)
            count = await self.db.clear_items(group_id, player.player_id, base_name, grade)
            if count == 0:
                return False, f"{player_name} 没有此道具"
            display = format_item_display(base_name, grade, 1)
            return True, f"已清除 {player_name} 的 {display}"
