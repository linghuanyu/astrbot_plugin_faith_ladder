"""道具抽奖 / 信仰点指令实现体。

装饰器全部留在 main.py；本模块只实现 `_impl`。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如测试）
    import logging
    logger = logging.getLogger(__name__)

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder import lottery_messages as messages
from astrbot_plugin_faith_ladder.cooldown import cooldown_check
from astrbot_plugin_faith_ladder.item_utils import extract_item_quantity
from astrbot_plugin_faith_ladder.messages import (
    LOTTERY_DECOMPOSE_COOLDOWN_MSG,
    LOTTERY_RECORD_COOLDOWN_MSG,
    PERMISSION_DENIED,
)
from astrbot_plugin_faith_ladder.text_utils import chunk_texts, to_halfwidth


class LotteryCommandsMixin:
    """道具抽奖 / 抽奖列表 / 道具分解 / 发扣信仰点。"""

    # ── 公共小工具 ──

    @staticmethod
    def _lottery_request_id(event: "AstrMessageEvent") -> Optional[str]:
        """宿主没给 message_id 时返回 None（调用方静默跳过幂等）。"""
        obj = getattr(event, "message_obj", None)
        mid = getattr(obj, "message_id", None)
        if not mid:
            raw = getattr(obj, "raw_message", None)
            if isinstance(raw, dict):
                mid = raw.get("message_id")
            else:
                mid = getattr(raw, "message_id", None)
        if not mid:
            mid = getattr(event, "message_id", None)
        text = str(mid).strip() if mid is not None else ""
        return text[: constants.LOTTERY_REQUEST_ID_MAX_LENGTH] or None

    def _lottery_group_id(self, event: "AstrMessageEvent") -> str:
        """群号必须是真实群；私聊/异常事件的空串与 None 不参与群累计。"""
        group_id = str(self._get_group_id(event) or "").strip()
        if not group_id or group_id.lower() in {"none", "null"}:
            return ""
        return group_id

    def _lottery_args(self, event: "AstrMessageEvent", *names: str) -> str:
        """按主名→别名取参数（_get_args 只做精确前缀匹配）。"""
        for name in names:
            args = self._get_args(event, name)
            if args or event.message_str.strip() == name:
                return args.strip()
        return ""

    def _lottery_unbound(self) -> str:
        return (
            "你尚未绑定 QQ，无法参与道具抽奖/分解。\n"
            "请让诸神使用「绑定QQ @你」完成绑定。"
        )

    # ── 道具抽奖 ──

    async def _lottery_draw_impl(self, event: "AstrMessageEvent"):
        # 参数必须先于闸门/绑定检查解析：「记录」是诸神指令，不受
        # feature_lottery_enabled 影响，也不能被发送者的 QQ 绑定挡住
        # （诸神自己不需要有玩家记录）。
        args = self._lottery_args(event, "道具抽奖", "抽奖", "lottery")
        parts = args.split(None, 1)
        is_record = bool(parts and parts[0] == "记录")
        if not is_record:
            blocked, gate_msg = await self._gate(event, "lottery_draw")
            if blocked:
                if gate_msg:
                    yield event.plain_result(gate_msg)
                return
        else:
            record_target = parts[1] if len(parts) > 1 else ""
            async for result in self._lottery_record_impl(event, record_target):
                yield result
            return

        group_id = self._lottery_group_id(event)
        player = await self._resolve_self_player(event)
        if not player:
            yield event.plain_result(self._lottery_unbound())
            return

        count = 1
        if args:
            norm = to_halfwidth(args).strip()
            if norm in ("十连", "十连抽", "10"):
                count = constants.LOTTERY_TEN_COUNT
            elif norm in ("单抽", "1"):
                count = 1
            else:
                yield event.plain_result(messages.LOTTERY_USAGE)
                return

        request_id = self._lottery_request_id(event)
        if request_id:
            try:
                replay = await self.lottery_service.find_replay(
                    group_id, player.player_id, "draw", request_id
                )
            except Exception:
                logger.exception("[Lottery] 回放检查失败，按新抽奖继续")
                replay = None
            if replay:
                yield event.plain_result(replay)
                return

        blocked, cd_msg = self._player_cooldown_block(
            event, "lottery_draw", self._lottery_cooldown_msg(),
            constants.INTERACTION_COOLDOWN_SECONDS,
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return
        # 先 claim 再进服务：同人并发第二条在这里被拦；失败再清掉
        self._player_cooldown_start(
            event, "lottery_draw", constants.INTERACTION_COOLDOWN_SECONDS
        )

        try:
            outcome = await self.lottery_service.draw(
                group_id, player.player_id, player.player_name,
                count=count, request_id=request_id,
            )
        except Exception:
            self._player_cooldown_clear(event, "lottery_draw")
            logger.exception("[Lottery] 抽奖失败，已回滚")
            yield event.plain_result("抽奖失败，已回滚；请稍后再试。")
            return

        if not outcome.ok or outcome.code == "replay":
            self._player_cooldown_clear(event, "lottery_draw")
        yield event.plain_result(outcome.reply)
        if outcome.rate_crossed and outcome.rate_notice:
            yield event.plain_result(
                messages.format_rate_broadcast(outcome.rate_notice)
            )

    async def _lottery_record_impl(
        self, event: "AstrMessageEvent", record_target: str
    ):
        """「道具抽奖 记录 <玩家名|@用户>」：诸神查看指定玩家的最近一次抽奖。

        与抽奖/分解不同：诸神不需要自己有玩家记录，也不需要绑定 QQ，因此这里
        不走 `_resolve_self_player`；冷却仍按发送者计，与抽奖/分解窗口独立。
        """
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        if not await self._check_perm(event):
            # 功能关闭时非诸神保持静默；开启时才回权限提示（与列表/重置一致）。
            if not self._cfg("feature_lottery_enabled"):
                self._stop_event_quietly(event)
                return
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return
        group_id = self._lottery_group_id(event)

        # 目标解析成功前不占冷却：用法写错或目标不存在不该烧掉 600 秒。
        target, error = await self._resolve_record_target(
            event, group_id, record_target
        )
        if error:
            yield event.plain_result(error)
            return

        blocked, cd_msg = self._player_cooldown_block(
            event, "lottery_record", LOTTERY_RECORD_COOLDOWN_MSG
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return
        self._player_cooldown_start(event, "lottery_record")
        try:
            rows = await self.lottery_service.recent_draws(
                group_id, target.player_id, 1
            )
        except Exception:
            self._player_cooldown_clear(event, "lottery_record")
            logger.exception("[Lottery] 读取抽奖记录失败")
            yield event.plain_result("读取抽奖记录失败，请稍后再试。")
            return
        if not rows:
            yield event.plain_result(f"{target.player_name} 暂无抽奖记录。")
        else:
            yield event.plain_result(
                messages.format_record(rows[0], target.player_name)
            )

    async def _resolve_record_target(
        self, event: "AstrMessageEvent", group_id: str, record_target: str
    ):
        """解析记录的目标玩家：@ 优先，其次第一个玩家名。返回 (player, error)。"""
        at_id = await self._get_at_user_id(event)
        if at_id:
            # 先认 QQ 绑定（最强），再按群名片兜底——与「赐予信仰点」一致。
            target = await self.db_manager.get_player_by_qq(group_id, at_id)
            if not target:
                target, err = await self._resolve_player_by_at(
                    group_id, at_id, event
                )
                if err:
                    return None, err
            if not target:
                return None, messages.NOT_FOUND_PLAYER.format(name=f"@{at_id}")
            return target, None

        words = record_target.split()
        if not words:
            return None, messages.LOTTERY_RECORD_USAGE
        name = words[0]
        target = await self.db_manager.get_player_by_name(group_id, name)
        if not target:
            return None, messages.NOT_FOUND_PLAYER.format(name=name)
        return target, None

    @staticmethod
    def _lottery_cooldown_msg() -> str:
        from astrbot_plugin_faith_ladder.messages import LOTTERY_COOLDOWN_MSG
        return LOTTERY_COOLDOWN_MSG

    # ── 抽奖列表 ──

    async def _lottery_list_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        if not await self._check_perm(event):
            # 功能关闭时非诸神保持静默；开启时才回权限提示。
            if not self._cfg("feature_lottery_enabled"):
                self._stop_event_quietly(event)
                return
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return
        group_id = self._lottery_group_id(event)
        cd_key = f"{group_id}:lottery_list"
        blocked, cd_msg = cooldown_check(
            self.cooldown_manager, cd_key,
            constants.LOTTERY_LIST_COOLDOWN_SECONDS, self._lottery_list_cd_msg(),
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return
        self.cooldown_manager.set_cooldown(cd_key)

        try:
            pool = self.lottery_service.pool_status()
            if pool.missing_file:
                self.cooldown_manager.clear_cooldown(cd_key)
                yield event.plain_result(messages.POOL_MISSING)
                return
            if pool.errors and pool.total == 0:
                self.cooldown_manager.clear_cooldown(cd_key)
                yield event.plain_result(messages.POOL_CONFIG_ERROR)
                return
            if pool.total == 0:
                self.cooldown_manager.clear_cooldown(cd_key)
                yield event.plain_result(messages.POOL_EMPTY)
                return

            rate_info = await self.lottery_service.rate_status(group_id)
            text = messages.format_pool_list(pool, rate_info)
            sent = await self._send_forward_text(event, group_id, "抽奖列表", text)
            if sent:
                if not pool.complete:
                    self.cooldown_manager.clear_cooldown(cd_key)
                return
            for chunk in chunk_texts(text.splitlines(), limit=1200, sep="\n"):
                yield event.plain_result(chunk)
            if not pool.complete:
                self.cooldown_manager.clear_cooldown(cd_key)
        except Exception:
            self.cooldown_manager.clear_cooldown(cd_key)
            logger.exception("[Lottery] 抽奖列表失败")
            yield event.plain_result("读取抽奖信息失败，请稍后再试。")

    @staticmethod
    def _lottery_list_cd_msg() -> str:
        from astrbot_plugin_faith_ladder.messages import LOTTERY_LIST_COOLDOWN_MSG
        return LOTTERY_LIST_COOLDOWN_MSG

    # ── 重置抽奖概率 ──

    async def _reset_lottery_rate_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        if not await self._check_perm(event):
            if not self._cfg("feature_lottery_enabled"):
                self._stop_event_quietly(event)
                return
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return
        group_id = self._lottery_group_id(event)

        args = self._lottery_args(
            event, "重置抽奖概率", "重置抽奖投入", "resetlotteryrate"
        )
        if args.strip() != "确认":
            yield event.plain_result(messages.LOTTERY_RESET_USAGE)
            return

        try:
            old = await self.lottery_service.reset_group_invested(group_id)
        except Exception:
            logger.exception("[Lottery] 重置抽奖累计失败")
            yield event.plain_result("重置抽奖概率失败，请稍后再试。")
            return
        logger.info(
            "[Lottery] %s 重置群 %s 抽奖累计投入：%s -> 0",
            event.get_sender_id(), group_id, old,
        )
        yield event.plain_result(messages.format_reset_rate_result(old))

    # ── 抽奖录入（超管替换奖池单条） ──

    @staticmethod
    def _pool_entry_args(event: "AstrMessageEvent") -> str:
        """取「抽奖录入」参数原文；不剥 @/CQ 码，避免道具名中的字符被误删。"""
        text = str(getattr(event, "message_str", "") or "").strip()
        for name in ("抽奖录入", "替换抽奖库", "替换奖池", "replacepool"):
            if text == name:
                return ""
            if text.startswith(name) and len(text) > len(name) and text[len(name)].isspace():
                return text[len(name):].strip()
        return ""

    async def _pool_entry_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        if not self._is_super_admin(event):
            if not self._cfg("feature_lottery_enabled"):
                self._stop_event_quietly(event)
                return
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        args = self._pool_entry_args(event)
        parts = args.split()
        if len(parts) not in (3, 4):
            yield event.plain_result(messages.POOL_ENTRY_USAGE)
            return

        faith, grade = parts[0], to_halfwidth(parts[1]).strip().upper()
        index: Optional[int] = None
        if len(parts) == 3:
            names = [parts[2]]
        else:
            pos_token = to_halfwidth(parts[2]).strip()
            if pos_token in ("1", "2"):
                index = int(pos_token)
                names = [parts[3]]
            else:
                names = [parts[2], parts[3]]

        try:
            result = self.lottery_service.pool_replace_item(
                faith, grade, names, index=index
            )
        except Exception:
            logger.exception("[Lottery] 抽奖录入失败")
            yield event.plain_result("更新奖池失败，请稍后再试。")
            return
        if not result.get("ok"):
            yield event.plain_result(result.get("error") or messages.POOL_ENTRY_USAGE)
            return
        logger.info(
            "[Lottery] %s 抽奖录入 %s.%s：%s",
            event.get_sender_id(), result.get("faith"), result.get("grade"),
            " / ".join(f"{old} -> {new}" for old, new in result.get("changes", [])),
        )
        yield event.plain_result(messages.format_pool_replace_result(result))

    # ── 道具分解 ──

    async def _lottery_decompose_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, "lottery_decompose")
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._lottery_group_id(event)
        player = await self._resolve_self_player(event)
        if not player:
            yield event.plain_result(self._lottery_unbound())
            return

        args = self._lottery_args(event, "道具分解", "分解道具", "decompose")
        if not args:
            yield event.plain_result(messages.DECOMPOSE_USAGE)
            return
        specs, error = self._parse_decompose_specs(args)
        if error:
            yield event.plain_result(error)
            return

        request_id = self._lottery_request_id(event)
        if request_id:
            try:
                replay = await self.lottery_service.find_replay(
                    group_id, player.player_id, "decompose", request_id
                )
            except Exception:
                logger.exception("[Lottery] 分解回放检查失败，按新分解继续")
                replay = None
            if replay:
                yield event.plain_result(replay)
                return

        blocked, cd_msg = self._player_cooldown_block(
            event, "lottery_decompose", LOTTERY_DECOMPOSE_COOLDOWN_MSG,
            constants.INTERACTION_COOLDOWN_SECONDS,
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return
        self._player_cooldown_start(
            event, "lottery_decompose", constants.INTERACTION_COOLDOWN_SECONDS
        )

        try:
            if len(specs) == 1:
                index, raw_name, quantity = specs[0]
                outcome = await self.lottery_service.decompose(
                    group_id, player.player_id, player.player_name,
                    index=index, raw_name=raw_name, quantity=quantity,
                    request_id=request_id,
                )
            else:
                outcome = await self.lottery_service.decompose_many(
                    group_id, player.player_id, player.player_name,
                    specs, request_id=request_id,
                )
        except Exception:
            self._player_cooldown_clear(event, "lottery_decompose")
            logger.exception("[Lottery] 分解失败，已回滚")
            yield event.plain_result("分解失败，已回滚；请稍后再试。")
            return
        if not outcome.ok:
            self._player_cooldown_clear(event, "lottery_decompose")
        yield event.plain_result(outcome.reply)

    @staticmethod
    def _parse_decompose_args(args: str):
        """解析单个分解项，返回 (text, index, raw_name, quantity, error)。"""
        text = (args or "").strip()
        quantity = None
        token, qty = extract_item_quantity(text)
        if qty is not None:
            text = token
            quantity = qty
        else:
            parts = text.rsplit(None, 1)
            if len(parts) == 2:
                maybe = to_halfwidth(parts[1]).strip()
                if maybe.isdigit():
                    text = parts[0].strip()
                    quantity = int(maybe)
        if quantity is None:
            quantity = 1
        if quantity <= 0 or quantity > constants.LOTTERY_MAX_DECOMPOSE_QUANTITY:
            return None, None, None, None, messages.BAD_QUANTITY
        if text.isdigit():
            return None, int(text), None, quantity, None
        return text, None, text, quantity, None

    @classmethod
    def _parse_decompose_specs(cls, args: str):
        """解析一条或多条分解项，返回 ([(index, raw_name, quantity), ...], error)。

        多个道具用逗号/分号/顿号/换行分隔；**不对整串做 to_halfwidth**，
        否则全角道具名会被归一化掉，按名字就找不到了。每个分隔段仍走
        `_parse_decompose_args`，数量写法与单条完全一致。
        """
        text = (args or "").strip()
        if not text:
            return [], messages.DECOMPOSE_USAGE
        segments = [seg.strip() for seg in re.split(r"[,，;；、\n]", text)]
        segments = [seg for seg in segments if seg]
        if not segments:
            return [], messages.DECOMPOSE_USAGE
        if len(segments) > constants.LOTTERY_MAX_DECOMPOSE_ITEMS:
            return [], messages.TOO_MANY_DECOMPOSE_ITEMS.format(
                limit=constants.LOTTERY_MAX_DECOMPOSE_ITEMS
            )
        specs = []
        for seg in segments:
            _, index, raw_name, quantity, error = cls._parse_decompose_args(seg)
            if error:
                return [], error
            specs.append((index, raw_name, quantity))
        return specs, None

    # ── 发扣信仰点 ──

    async def _grant_faith_points_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        async for result in self._change_faith_points_core(event, grant=True):
            yield result

    async def _take_faith_points_impl(self, event: "AstrMessageEvent"):
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        async for result in self._change_faith_points_core(event, grant=False):
            yield result

    async def _change_faith_points_core(self, event: "AstrMessageEvent", grant: bool):
        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())
        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return
        cmd = "赐予信仰点" if grant else "扣除信仰点"
        args = self._lottery_args(
            event, cmd,
            "givefaith" if grant else "takefaith",
        )
        target, amount, error = await self._parse_points_args(event, group_id, args, grant)
        if error:
            yield event.plain_result(error)
            return

        request_id = self._lottery_request_id(event)
        try:
            if grant:
                outcome = await self.lottery_service.grant_points(
                    group_id, target.player_id, target.player_name,
                    amount, operator_id=user_id, request_id=request_id,
                )
            else:
                outcome = await self.lottery_service.take_points(
                    group_id, target.player_id, target.player_name,
                    amount, operator_id=user_id, request_id=request_id,
                )
        except Exception:
            logger.exception("[Lottery] 信仰点变更失败，已回滚")
            yield event.plain_result("信仰点变更失败，请稍后再试。")
            return
        yield event.plain_result(outcome.reply)

    async def _parse_points_args(self, event, group_id, args, grant):
        usage = messages.GRANT_USAGE if grant else messages.TAKE_USAGE
        if not args:
            return None, 0, usage
        at_id = await self._get_at_user_id(event)
        if at_id:
            target = await self.db_manager.get_player_by_qq(group_id, at_id)
            if not target:
                target, err = await self._resolve_player_by_at(group_id, at_id, event)
                if err:
                    return None, 0, err
            amount_text = args.strip()
            if not target:
                return None, 0, "无法识别接收方，请指定玩家名或 @ 玩家。"
        else:
            parts = args.split()
            if len(parts) != 2:
                return None, 0, usage
            name, amount_text = parts
            target = await self.db_manager.get_player_by_name(group_id, name)
            if not target:
                return None, 0, messages.NOT_FOUND_PLAYER.format(name=name)

        try:
            amount = int(to_halfwidth(amount_text))
        except (TypeError, ValueError):
            return None, 0, "信仰点数量必须是整数。"
        if amount <= 0:
            return None, 0, "信仰点数量必须为正整数。"
        if amount > constants.FAITH_POINTS_MAX_ADMIN_DELTA:
            return None, 0, messages.ADMIN_DELTA_TOO_LARGE.format(
                limit=constants.FAITH_POINTS_MAX_ADMIN_DELTA
            )
        return target, amount, None
